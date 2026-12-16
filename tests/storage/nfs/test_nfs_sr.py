from __future__ import annotations

import pytest

from lib import config
from lib.commands import SSHCommandFailed
from lib.common import MAX_VDI_SIZE, GiB, InterruptShield, vm_image, wait_for
from lib.host import Host
from lib.sr import SR
from lib.vdi import VDI, ImageFormat
from lib.vm import VM
from tests.storage import (
    CoalesceOperation,
    XVACompression,
    coalesce_integrity,
    full_vdi_write,
    live_resize_integrity,
    live_resize_paused_vm,
    live_resize_refused,
    live_resize_refused_during_migration,
    start_vm,
    vdi_export_import,
    vdi_is_open,
    vdi_on_boot_reset,
    xva_export_import,
)

# Requirements:
# - one XCP-ng host >= 8.0 with an additional unused disk for the SR
# - a second host for the live resize tests with a live migration and on a non-master host
# - sm, blktap and xapi with live VDI resize (see LIVE_RESIZE_MIN_VERSIONS) for the live resize tests

# Make sure this fixture is called before the parametrized one
@pytest.mark.usefixtures('image_format')
class TestNFSSR:
    @pytest.mark.quicktest
    @pytest.mark.parametrize('dispatch_nfs', ['nfs_sr', 'nfs4_sr'], indirect=True)
    def test_quicktest(self, dispatch_nfs: SR) -> None:
        sr = dispatch_nfs
        sr.run_quicktest()

    @pytest.mark.parametrize('dispatch_nfs', ['vdi_on_nfs_sr', 'vdi_on_nfs4_sr'], indirect=True)
    def test_vdi_is_not_open(self, dispatch_nfs: VDI) -> None:
        vdi = dispatch_nfs
        assert not vdi_is_open(vdi)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('hostA2')
    # Make sure this fixture is called before the parametrized one
    @pytest.mark.usefixtures('vm_ref')
    @pytest.mark.parametrize('dispatch_nfs', ['vm_on_nfs_sr', 'vm_on_nfs4_sr'], indirect=True)
    def test_plugin_nfs_on_on_slave(self, dispatch_nfs: VM) -> None:
        vm = dispatch_nfs
        vm.start()
        vm.wait_for_os_booted()
        host = vm.get_residence_host()

        vdi = vm.vdis[0]
        image_format = vdi.get_image_format() or "vhd"

        vdi_path = f"/run/sr-mount/{vdi.sr.uuid}/{vdi.uuid}.{image_format}"

        # nfs-on-slave returns an error when the VDI is open on the host.
        # Otherwise, it return "success", including in case "path" doesn't exist
        with pytest.raises(SSHCommandFailed) as excinfo:
            host.call_plugin("nfs-on-slave", "check", {"path": vdi_path})

        # The output of the host plugin would have "stdout: NfsCheckException"
        # and information about which process has the path open.
        assert "NfsCheckException" in excinfo.value.stdout

        for member in host.pool.hosts:
            # skip the host where the VM is running
            if member.uuid == host.uuid:
                continue
            member.call_plugin("nfs-on-slave", "check", {"path": vdi_path})

        vm.shutdown(verify=True)

    @pytest.mark.parametrize('dispatch_nfs', ['vdi_on_nfs_sr', 'vdi_on_nfs4_sr'], indirect=True)
    def test_vdi_image_format(self, dispatch_nfs: VDI, image_format: ImageFormat) -> None:
        fmt = dispatch_nfs.get_image_format()
        # feature-detect: if the SM doesn't report image-format, skip this check
        if not fmt:
            pytest.skip("SM does not report sm-config:image-format; skipping format check")
        assert fmt == image_format

    @pytest.mark.small_vm # run with a small VM to test the features
    @pytest.mark.big_vm # and ideally with a big VM to test it scales
    # Make sure this fixture is called before the parametrized one
    @pytest.mark.usefixtures('vm_ref')
    @pytest.mark.parametrize('dispatch_nfs', ['vm_on_nfs_sr', 'vm_on_nfs4_sr'], indirect=True)
    def test_start_and_shutdown_VM(self, dispatch_nfs: VM) -> None:
        vm = dispatch_nfs
        vm.start()
        vm.wait_for_os_booted()
        vm.shutdown(verify=True)

    @pytest.mark.small_vm
    @pytest.mark.big_vm
    # Make sure this fixture is called before the parametrized one
    @pytest.mark.usefixtures('vm_ref')
    @pytest.mark.parametrize('dispatch_nfs', ['vm_on_nfs_sr', 'vm_on_nfs4_sr'], indirect=True)
    def test_snapshot(self, dispatch_nfs: VM) -> None:
        vm = dispatch_nfs
        vm.start()
        try:
            vm.wait_for_os_booted()
            vm.test_snapshot_on_running_vm()
        finally:
            vm.shutdown(verify=True)

    @pytest.mark.small_vm
    @pytest.mark.parametrize('dispatch_nfs', ['vdi_on_nfs_sr', 'vdi_on_nfs4_sr'], indirect=True)
    @pytest.mark.parametrize('vdi_op', ['snapshot', 'clone'])
    def test_coalesce(self, storage_test_vm: VM, dispatch_nfs: VDI, vdi_op: CoalesceOperation,
                      interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        if "NFS4" in dispatch_nfs.sr.get_name_label() and config.volume_size(image_format) > 20 * GiB:
            pytest.skip("Skipping NFSv4 large VDI test (known performance issue)")
        coalesce_integrity(storage_test_vm, dispatch_nfs, vdi_op, interrupt_shield, image_format)

    @pytest.mark.small_vm
    @pytest.mark.disk_throughput_intensive
    def test_full_vdi_write(self, storage_test_vm: VM, vdi_on_nfs_sr: VDI, interrupt_shield: InterruptShield) -> None:
        full_vdi_write(storage_test_vm, vdi_on_nfs_sr, interrupt_shield)

    @pytest.mark.small_vm
    def test_invalid_vdi_size(self, nfs_sr: SR, image_format: ImageFormat) -> None:
        with pytest.raises(SSHCommandFailed) as excinfo:
            nfs_sr.create_vdi(virtual_size=MAX_VDI_SIZE[image_format] + 1)
        assert 'VDI Invalid size' in excinfo.value.stdout

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    @pytest.mark.parametrize('dispatch_nfs', ['nfs_sr', 'nfs4_sr'], ids=['cbt-nfs_sr', 'cbt-nfs4_sr'], indirect=True)
    def test_live_resize_vdi(self, storage_test_vm: VM, dispatch_nfs: SR, image_format: ImageFormat,
                             interrupt_shield: InterruptShield) -> None:
        live_resize_integrity(storage_test_vm, dispatch_nfs, image_format, interrupt_shield, cbt=True)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_refused(self, storage_test_vm: VM, nfs_sr: SR, image_format: ImageFormat,
                                     interrupt_shield: InterruptShield) -> None:
        live_resize_refused(storage_test_vm, nfs_sr, image_format, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_paused_vm(self, vm_on_nfs_sr: VM, nfs_sr: SR, image_format: ImageFormat,
                                       interrupt_shield: InterruptShield) -> None:
        live_resize_paused_vm(vm_on_nfs_sr, nfs_sr, image_format, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_on_slave(self, hostA2: Host, vm_on_nfs_sr: VM, nfs_sr: SR, image_format: ImageFormat,
                                      interrupt_shield: InterruptShield) -> None:
        # SM runs the resize on the master, while the tapdisk to pause runs on the slave
        vm = vm_on_nfs_sr
        start_vm(vm, hostA2, interrupt_shield)
        live_resize_integrity(vm, nfs_sr, image_format, interrupt_shield, cbt=True, reboot=True)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_during_migration(self, host: Host, hostA2: Host, vm_on_nfs_sr: VM, nfs_sr: SR,
                                              image_format: ImageFormat,
                                              interrupt_shield: InterruptShield) -> None:
        vm = vm_on_nfs_sr
        start_vm(vm, host, interrupt_shield)
        live_resize_refused_during_migration(vm, nfs_sr, image_format, interrupt_shield, dest_host=hostA2)

    @pytest.mark.small_vm
    # Make sure this fixture is called before the parametrized one
    @pytest.mark.usefixtures('vm_ref')
    @pytest.mark.parametrize('dispatch_nfs', ['vm_on_nfs_sr', 'vm_on_nfs4_sr'], indirect=True)
    @pytest.mark.parametrize("compression", ["none", "gzip", "zstd"])
    def test_xva_export_import(self, dispatch_nfs: VM, compression: XVACompression, temp_large_dir: str,
                               interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        if "NFS4" in dispatch_nfs.vdis[0].sr.get_name_label() and config.write_volume_cap(image_format) > 20 * GiB:
            pytest.skip("Skipping NFSv4 large VDI test (known performance issue)")
        xva_export_import(dispatch_nfs, compression, temp_large_dir, interrupt_shield, image_format)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('vm_ref')
    @pytest.mark.parametrize('dispatch_nfs', ['vm_on_nfs_sr', 'vm_on_nfs4_sr'], indirect=True)
    def test_xva_export_import_with_snapshot(self, dispatch_nfs: VM, temp_large_dir: str,
                                             interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        if "NFS4" in dispatch_nfs.vdis[0].sr.get_name_label() and config.write_volume_cap(image_format) > 20 * GiB:
            pytest.skip("Skipping NFSv4 large VDI test (known performance issue)")
        xva_export_import(dispatch_nfs, 'zstd', temp_large_dir, interrupt_shield, image_format, with_snapshot=True)

    @pytest.mark.small_vm
    @pytest.mark.parametrize('dispatch_nfs', ['nfs_sr', 'nfs4_sr'], indirect=True)
    def test_vdi_export_import(self, storage_test_vm: VM, dispatch_nfs: SR, image_format: ImageFormat,
                               temp_large_dir: str, interrupt_shield: InterruptShield) -> None:
        if "NFS4" in dispatch_nfs.get_name_label() and config.write_volume_cap(image_format) > 20 * GiB:
            pytest.skip("Skipping NFSv4 large VDI test (known performance issue)")
        vdi_export_import(storage_test_vm, dispatch_nfs, image_format, temp_large_dir, interrupt_shield)

    @pytest.mark.small_vm
    # Make sure this fixture is called before the parametrized one
    @pytest.mark.usefixtures('vm_ref')
    @pytest.mark.parametrize('dispatch_nfs', ['vm_on_nfs_sr', 'vm_on_nfs4_sr'], indirect=True)
    def test_vdi_on_boot_reset(self, dispatch_nfs: VM, interrupt_shield: InterruptShield) -> None:
        vdi_on_boot_reset(dispatch_nfs, interrupt_shield)

    # *** tests with reboots (longer tests).

    @pytest.mark.reboot
    @pytest.mark.small_vm
    # Make sure this fixture is called before the parametrized one
    @pytest.mark.usefixtures('vm_ref')
    @pytest.mark.parametrize('dispatch_nfs', ['vm_on_nfs_sr', 'vm_on_nfs4_sr'], indirect=True)
    def test_reboot(self, host: Host, dispatch_nfs: VM) -> None:
        vm = dispatch_nfs
        sr = vm.get_sr()
        host.reboot(verify=True)
        wait_for(sr.all_pbds_attached, "Wait for PBD attached")
        # start the VM as a way to check that the underlying SR is operational
        vm.start(on=host.uuid)
        vm.wait_for_os_booted()
        vm.shutdown(verify=True)

    # *** End of tests with reboots
