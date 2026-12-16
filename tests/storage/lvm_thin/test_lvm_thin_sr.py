from __future__ import annotations

import pytest

from lib.common import InterruptShield
from lib.sr import SR
from lib.vdi import ImageFormat
from lib.vm import VM
from tests.storage import (
    live_resize_failure,
    live_resize_integrity,
    live_resize_paused_vm,
)

# Requirements:
# - one XCP-ng host with an additional unused disk for the SR
# - sm, blktap and xapi with live VDI resize (see LIVE_RESIZE_MIN_VERSIONS)

# only the live resize tests, where thin differs from thick: an attached VDI is inflated, and stays so as it grows
@pytest.mark.usefixtures("lvm_thin_sr")
# attached VDIs are fully inflated, up to the format maximum with --volume-size FORMAT_MAX
@pytest.mark.thick_provisioned
class TestLVMThinSR:
    @pytest.mark.small_vm
    @pytest.mark.parametrize("cbt", [False, True], ids=["no_cbt", "cbt"])
    def test_live_resize_vdi(self, storage_test_vm: VM, lvm_thin_sr: SR, image_format: ImageFormat,
                             interrupt_shield: InterruptShield, cbt: bool) -> None:
        live_resize_integrity(storage_test_vm, lvm_thin_sr, image_format, interrupt_shield, cbt=cbt)

    @pytest.mark.small_vm
    def test_live_resize_vdi_paused_vm(self, vm_on_lvm_thin_sr: VM, lvm_thin_sr: SR, image_format: ImageFormat,
                                       interrupt_shield: InterruptShield) -> None:
        live_resize_paused_vm(vm_on_lvm_thin_sr, lvm_thin_sr, image_format, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.parametrize("fistpoint", ['LVHDRT_inflate_after_setSizePhys'])
    def test_live_resize_vdi_failure(self, storage_test_vm: VM, lvm_thin_sr: SR, image_format: ImageFormat,
                                     interrupt_shield: InterruptShield, exit_on_fistpoint: None,
                                     fistpoint: str) -> None:
        live_resize_failure(storage_test_vm, lvm_thin_sr, image_format, interrupt_shield, fistpoint)
