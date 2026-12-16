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
    LVM_INFLATE_FISTPOINTS,
    CoalesceOperation,
    XVACompression,
    coalesce_integrity,
    full_vdi_write,
    import_running_vm,
    live_resize_failure,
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
# - a second host with a local SR for the live resize test with a storage migration
# - sm, blktap and xapi with live VDI resize (see LIVE_RESIZE_MIN_VERSIONS) for the live resize tests

@pytest.mark.usefixtures("lvm_sr")
@pytest.mark.thick_provisioned
class TestLVMSR:
    @pytest.mark.quicktest
    def test_quicktest(self, lvm_sr: SR) -> None:
        lvm_sr.run_quicktest()

    def test_vdi_is_not_open(self, vdi_on_lvm_sr: VDI) -> None:
        assert not vdi_is_open(vdi_on_lvm_sr)

    def test_vdi_image_format(self, vdi_on_lvm_sr: VDI, image_format: ImageFormat) -> None:
        fmt = vdi_on_lvm_sr.get_image_format()
        # feature-detect: if the SM doesn't report image-format, skip this check
        if not fmt:
            pytest.skip("SM does not report sm-config:image-format; skipping format check")
        assert fmt == image_format

    @pytest.mark.small_vm # run with a small VM to test the features
    @pytest.mark.big_vm # and ideally with a big VM to test it scales
    def test_start_and_shutdown_VM(self, vm_on_lvm_sr: VM) -> None:
        vm = vm_on_lvm_sr
        vm.start()
        vm.wait_for_os_booted()
        vm.shutdown(verify=True)

    @pytest.mark.small_vm
    @pytest.mark.big_vm
    def test_snapshot(self, vm_on_lvm_sr: VM) -> None:
        vm = vm_on_lvm_sr
        vm.start()
        try:
            vm.wait_for_os_booted()
            vm.test_snapshot_on_running_vm()
        finally:
            vm.shutdown(verify=True)

    @pytest.mark.small_vm
    @pytest.mark.big_vm
    def test_failing_resize_vdi_on_inflate_after_setSize(
        self, host: Host, lvm_sr: SR, vm_on_lvm_sr: VM, exit_on_fistpoint: None
    ) -> None:
        vm = vm_on_lvm_sr
        lvinflate = ""
        vdi = VDI(vm.vdi_uuids()[0], host=vm.host)
        new_size = vdi.get_virtual_size() + (1 * 1024 * 1024 * 1024) # Adding a 1GiB to size

        with FistPoint(vm.host, "LVHDRT_inflate_after_setSize"), pytest.raises(SSHCommandFailed) as exc_info:
            vdi.resize(new_size)
        logging.info(exc_info)

        lvlist = host.lvs(f"VG_XenStorage-{lvm_sr.uuid}")
        for lv in lvlist:
            if lv.startswith("inflate_"):
                logging.info(f"Found inflate journal following error: {lv}")
                lvinflate = lv

        logging.info(f"Launching SR scan for {lvm_sr.uuid} to resolve failure")
        try:
            host.xe("sr-scan", {"uuid": lvm_sr.uuid})
        except SSHCommandFailed as e:
            assert False, f"Failing to scan following a inflate error {e}"
        assert lvinflate not in host.lvs(f"VG_XenStorage-{lvm_sr.uuid}"), \
            "Inflate journal still exist following the scan"

    @pytest.mark.small_vm
    @pytest.mark.big_vm
    def test_failing_resize_vdi_on_inflate_after_setSizePhys(
        self, host: Host, lvm_sr: SR, vm_on_lvm_sr: VM, exit_on_fistpoint: None
    ) -> None:
        vm = vm_on_lvm_sr
        lvinflate = ""
        vdi = VDI(vm.vdi_uuids()[0], host=vm.host)
        new_size = vdi.get_virtual_size() + (1 * 1024 * 1024 * 1024) # Adding a 1GiB to size

        with FistPoint(vm.host, "LVHDRT_inflate_after_setSizePhys"), pytest.raises(SSHCommandFailed) as exc_info:
            vdi.resize(new_size)
        logging.info(exc_info)

        lvlist = host.lvs(f"VG_XenStorage-{lvm_sr.uuid}")
        for lv in lvlist:
            if lv.startswith("inflate_"):
                logging.info(f"Found inflate journal following error: {lv}")
                lvinflate = lv

        logging.info(f"Launching SR scan for {lvm_sr.uuid} to resolve failure")
        try:
            host.xe("sr-scan", {"uuid": lvm_sr.uuid})
        except SSHCommandFailed as e:
            assert False, f"Failing to scan following a inflate error {e}"
        assert lvinflate not in host.lvs(f"VG_XenStorage-{lvm_sr.uuid}"), \
            "Inflate journal still exist following the scan"

    @pytest.mark.small_vm
    @pytest.mark.parametrize("vdi_op", ["snapshot", "clone"])
    def test_coalesce(self, storage_test_vm: VM, vdi_on_lvm_sr: VDI, vdi_op: CoalesceOperation,
                      interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        coalesce_integrity(storage_test_vm, vdi_on_lvm_sr, vdi_op, interrupt_shield, image_format)

    @pytest.mark.small_vm
    @pytest.mark.disk_throughput_intensive
    def test_full_vdi_write(self, storage_test_vm: VM, vdi_on_lvm_sr: VDI, interrupt_shield: InterruptShield) -> None:
        full_vdi_write(storage_test_vm, vdi_on_lvm_sr, interrupt_shield)

    @pytest.mark.small_vm
    def test_invalid_vdi_size(self, lvm_sr: SR, image_format: ImageFormat) -> None:
        with pytest.raises(SSHCommandFailed) as excinfo:
            lvm_sr.create_vdi(virtual_size=MAX_VDI_SIZE[image_format] + 1)
        assert 'VDI Invalid size' in excinfo.value.stdout

    @pytest.mark.small_vm
    @pytest.mark.parametrize("compression", ["none", "gzip", "zstd"])
    def test_xva_export_import(self, vm_on_lvm_sr: VM, compression: XVACompression, temp_large_dir: str,
                               interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        xva_export_import(vm_on_lvm_sr, compression, temp_large_dir, interrupt_shield, image_format)

    @pytest.mark.small_vm
    def test_xva_export_import_with_snapshot(self, vm_on_lvm_sr: VM, temp_large_dir: str,
                                             interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        xva_export_import(vm_on_lvm_sr, 'zstd', temp_large_dir, interrupt_shield, image_format, with_snapshot=True)

    @pytest.mark.small_vm
    def test_vdi_export_import(self, storage_test_vm: VM, lvm_sr: SR, image_format: ImageFormat, temp_large_dir: str,
                               interrupt_shield: InterruptShield) -> None:
        vdi_export_import(storage_test_vm, lvm_sr, image_format, temp_large_dir, interrupt_shield)

    @pytest.mark.small_vm
    def test_vdi_on_boot_reset(self, vm_on_lvm_sr: VM, image_format: ImageFormat, interrupt_shield: InterruptShield,
                               request: pytest.FixtureRequest) -> None:
        # XCPNG-4041: investigate why on-boot reset fails with qcow2 on LVM:
        #   Error code: SR_BACKEND_FAILURE_1200
        #   Error parameters: , [Errno 22] Invalid argument,
        if image_format == 'qcow2':
            request.applymarker(pytest.mark.xfail(reason="on-boot reset fails with qcow2 on LVM"))
        vdi_on_boot_reset(vm_on_lvm_sr, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    @pytest.mark.parametrize("cbt", [False, True], ids=["no_cbt", "cbt"])
    def test_live_resize_vdi(self, storage_test_vm: VM, lvm_sr: SR, image_format: ImageFormat,
                             interrupt_shield: InterruptShield, cbt: bool) -> None:
        live_resize_integrity(storage_test_vm, lvm_sr, image_format, interrupt_shield, cbt=cbt)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_refused(self, storage_test_vm: VM, lvm_sr: SR, image_format: ImageFormat,
                                     interrupt_shield: InterruptShield) -> None:
        live_resize_refused(storage_test_vm, lvm_sr, image_format, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_paused_vm(self, vm_on_lvm_sr: VM, lvm_sr: SR, image_format: ImageFormat,
                                       interrupt_shield: InterruptShield) -> None:
        live_resize_paused_vm(vm_on_lvm_sr, lvm_sr, image_format, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    @pytest.mark.parametrize("fistpoint", LVM_INFLATE_FISTPOINTS)
    def test_live_resize_vdi_failure(self, storage_test_vm: VM, lvm_sr: SR, image_format: ImageFormat,
                                     interrupt_shield: InterruptShield, exit_on_fistpoint: None,
                                     fistpoint: str) -> None:
        live_resize_failure(storage_test_vm, lvm_sr, image_format, interrupt_shield, fistpoint)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_during_storage_migration(self, host: Host, hostA2: Host, local_sr_on_hostA2: SR,
                                                      lvm_sr: SR, vm_ref: str, image_format: ImageFormat,
                                                      interrupt_shield: InterruptShield) -> None:
        vm = import_running_vm(host, vm_ref, lvm_sr, interrupt_shield)
        live_resize_refused_during_migration(vm, lvm_sr, image_format, interrupt_shield, dest_host=hostA2,
                                             dest_sr=local_sr_on_hostA2)

    # *** tests with reboots (longer tests).

    @pytest.mark.reboot
    @pytest.mark.small_vm
    def test_reboot(self, host: Host, lvm_sr: SR, vm_on_lvm_sr: VM) -> None:
        sr = lvm_sr
        vm = vm_on_lvm_sr
        host.reboot(verify=True)
        wait_for(sr.all_pbds_attached, "Wait for PBD attached")
        # start the VM as a way to check that the underlying SR is operational
        vm.start()
        vm.wait_for_os_booted()
        vm.shutdown(verify=True)

    # *** End of tests with reboots
