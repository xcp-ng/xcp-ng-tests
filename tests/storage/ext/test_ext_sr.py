from __future__ import annotations

import pytest

import logging

from lib.commands import SSHCommandFailed
from lib.common import MAX_VDI_SIZE, InterruptShield, vm_image, wait_for
from lib.fistpoint import FistPoint
from lib.host import Host
from lib.sr import SR
from lib.vdi import VDI, ImageFormat
from lib.vm import VM
from tests.storage import (
    CoalesceOperation,
    XVACompression,
    coalesce_integrity,
    full_vdi_write,
    import_running_vm,
    live_resize_integrity,
    live_resize_paused_vm,
    live_resize_refused,
    live_resize_refused_during_migration,
    try_to_create_sr_with_missing_device,
    vdi_export_import,
    vdi_is_open,
    vdi_on_boot_reset,
    xva_export_import,
)

# Requirements:
# - one XCP-ng host with an additional unused disk for the SR
# - a second host with a local SR for the live resize storage migration and non-master (EXT SR) tests
# - sm, blktap and xapi with live VDI resize (see LIVE_RESIZE_MIN_VERSIONS) for the live resize tests

@pytest.mark.usefixtures("ext_sr")
class TestEXTSR:
    @pytest.mark.quicktest
    def test_quicktest(self, ext_sr: SR) -> None:
        ext_sr.run_quicktest()

    def test_vdi_is_not_open(self, vdi_on_ext_sr: VDI) -> None:
        assert not vdi_is_open(vdi_on_ext_sr)

    def test_vdi_image_format(self, vdi_on_ext_sr: VDI, image_format: ImageFormat) -> None:
        fmt = vdi_on_ext_sr.get_image_format()
        # feature-detect: if the SM doesn't report image-format, skip this check
        if not fmt:
            pytest.skip("SM does not report sm-config:image-format; skipping format check")
        assert fmt == image_format

    @pytest.mark.small_vm # run with a small VM to test the features
    @pytest.mark.big_vm # and ideally with a big VM to test it scales
    def test_start_and_shutdown_VM(self, vm_on_ext_sr: VM) -> None:
        vm = vm_on_ext_sr
        vm.start()
        vm.wait_for_os_booted()
        vm.shutdown(verify=True)

    @pytest.mark.small_vm
    @pytest.mark.big_vm
    def test_snapshot(self, vm_on_ext_sr: VM) -> None:
        vm = vm_on_ext_sr
        vm.start()
        try:
            vm.wait_for_os_booted()
            vm.test_snapshot_on_running_vm()
        finally:
            vm.shutdown(verify=True)

    @pytest.mark.small_vm
    @pytest.mark.parametrize("vdi_op", ["snapshot", "clone"])
    def test_coalesce(self, storage_test_vm: VM, vdi_on_ext_sr: VDI, vdi_op: CoalesceOperation,
                      interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        coalesce_integrity(storage_test_vm, vdi_on_ext_sr, vdi_op, interrupt_shield, image_format)

    @pytest.mark.small_vm
    @pytest.mark.parametrize("compression", ["none", "gzip", "zstd"])
    def test_xva_export_import(self, vm_on_ext_sr: VM, compression: XVACompression, temp_large_dir: str,
                               interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        xva_export_import(vm_on_ext_sr, compression, temp_large_dir, interrupt_shield, image_format)

    @pytest.mark.small_vm
    def test_xva_export_import_with_snapshot(self, vm_on_ext_sr: VM, temp_large_dir: str,
                                             interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        xva_export_import(vm_on_ext_sr, 'zstd', temp_large_dir, interrupt_shield, image_format, with_snapshot=True)

    @pytest.mark.small_vm
    def test_vdi_export_import(self, storage_test_vm: VM, ext_sr: SR, image_format: ImageFormat, temp_large_dir: str,
                               interrupt_shield: InterruptShield) -> None:
        vdi_export_import(storage_test_vm, ext_sr, image_format, temp_large_dir, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.disk_throughput_intensive
    def test_full_vdi_write(self, storage_test_vm: VM, vdi_on_ext_sr: VDI, interrupt_shield: InterruptShield) -> None:
        full_vdi_write(storage_test_vm, vdi_on_ext_sr, interrupt_shield)

    @pytest.mark.small_vm
    def test_invalid_vdi_size(self, ext_sr: SR, image_format: ImageFormat) -> None:
        with pytest.raises(SSHCommandFailed) as excinfo:
            ext_sr.create_vdi(virtual_size=MAX_VDI_SIZE[image_format] + 1)
        assert 'VDI Invalid size' in excinfo.value.stdout

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    @pytest.mark.parametrize("cbt", [False, True], ids=["no_cbt", "cbt"])
    def test_live_resize_vdi(self, storage_test_vm: VM, ext_sr: SR, image_format: ImageFormat,
                             interrupt_shield: InterruptShield, cbt: bool) -> None:
        live_resize_integrity(storage_test_vm, ext_sr, image_format, interrupt_shield, cbt=cbt)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_refused(self, storage_test_vm: VM, ext_sr: SR, image_format: ImageFormat,
                                     interrupt_shield: InterruptShield) -> None:
        live_resize_refused(storage_test_vm, ext_sr, image_format, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_paused_vm(self, vm_on_ext_sr: VM, ext_sr: SR, image_format: ImageFormat,
                                       interrupt_shield: InterruptShield) -> None:
        live_resize_paused_vm(vm_on_ext_sr, ext_sr, image_format, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_during_storage_migration(self, host: Host, hostA2: Host, local_sr_on_hostA2: SR,
                                                      ext_sr: SR, vm_ref: str, image_format: ImageFormat,
                                                      interrupt_shield: InterruptShield) -> None:
        vm = import_running_vm(host, vm_ref, ext_sr, interrupt_shield)
        live_resize_refused_during_migration(vm, ext_sr, image_format, interrupt_shield, dest_host=hostA2,
                                             dest_sr=local_sr_on_hostA2)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_on_slave(self, hostA2: Host, local_sr_on_hostA2: SR, vm_ref: str,
                                      image_format: ImageFormat, interrupt_shield: InterruptShield) -> None:
        # not ext_sr: the SR and the tapdisk are on the slave, the resize is requested on the master
        sr = local_sr_on_hostA2
        if sr.get_type() != 'ext':
            pytest.skip(f"the local SR of {hostA2} isn't an EXT SR")
        vm = import_running_vm(hostA2, vm_ref, sr, interrupt_shield)
        live_resize_integrity(vm, sr, image_format, interrupt_shield, cbt=True, reboot=True)

    # *** tests with reboots (longer tests).

    @pytest.mark.small_vm
    @pytest.mark.big_vm
    def test_blktap_activate_failure(self, vm_on_ext_sr: VM) -> None:
        from lib.fistpoint import FistPoint
        vm = vm_on_ext_sr
        with FistPoint(vm.host, "blktap_activate_inject_failure"), pytest.raises(SSHCommandFailed):
            vm.start()
            vm.shutdown(force=True)

    @pytest.mark.small_vm
    @pytest.mark.big_vm
    def test_resize_vdi(self, vm_on_ext_sr: VM) -> None:
        vm = vm_on_ext_sr
        vdi = VDI(vm.vdi_uuids()[0], host=vm.host)
        old_size = vdi.get_virtual_size()
        new_size = old_size + (1 * 1024 * 1024 * 1024) # Adding a 1GiB to size

        vdi.resize(new_size)

        assert vdi.get_virtual_size() == new_size

    @pytest.mark.small_vm
    @pytest.mark.big_vm
    def test_failing_resize_vdi(self, host: Host, ext_sr: SR, vm_on_ext_sr: VM, exit_on_fistpoint: None) -> None:
        vm = vm_on_ext_sr
        vdi = VDI(vm.vdi_uuids()[0], host=vm.host)
        old_size = vdi.get_virtual_size()
        new_size = old_size + (1 * 1024 * 1024 * 1024) # Adding a 1GiB to size

        with FistPoint(vm.host, "LVHDRT_inflate_after_setSize"):
            try:
                vdi.resize(new_size)
            except SSHCommandFailed:
                logging.info(f"Launching SR scan for {ext_sr} after failure")
                host.xe("sr-scan", {"uuid": ext_sr.uuid})

        assert vdi.get_virtual_size() == new_size

    @pytest.mark.reboot
    @pytest.mark.small_vm
    def test_reboot(self, host: Host, ext_sr: SR, vm_on_ext_sr: VM) -> None:
        sr = ext_sr
        vm = vm_on_ext_sr
        host.reboot(verify=True)
        wait_for(sr.all_pbds_attached, "Wait for PBD attached")
        # start the VM as a way to check that the underlying SR is operational
        vm.start()
        vm.wait_for_os_booted()
        vm.shutdown(verify=True)

    @pytest.mark.small_vm
    def test_vdi_on_boot_reset(self, vm_on_ext_sr: VM, interrupt_shield: InterruptShield) -> None:
        vdi_on_boot_reset(vm_on_ext_sr, interrupt_shield)

    # *** End of tests with reboots
