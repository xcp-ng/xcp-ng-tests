from __future__ import annotations

import pytest

from lib.commands import SSHCommandFailed
from lib.common import InterruptShield
from lib.sr import SR
from lib.vdi import VDI, ImageFormat
from lib.vm import VM
from tests.storage import (
    CoalesceOperation,
    coalesce_integrity,
    compressed_image_import,
    compressed_image_scan,
    compressed_vdi_export,
    compressed_vdi_read_write,
    internal_snapshot_image_scan,
)

# Support of QCOW2 images with compressed clusters, as users can bring them (import, or copy and sr-scan).
# XCP-ng never writes compressed clusters itself, the tests build them with qemu-img in the dom0.
#
# Requirements:
# - one XCP-ng host with an additional unused disk for the SR
# - a Linux VM (the compressible data is written with dd)
# - run with --image-format=qcow2 (the tests are skipped for other formats)

EXTENDED_L2 = pytest.mark.parametrize('extended_l2', [False, True], ids=['standard_l2', 'extended_l2'])

# xapi imports QCOW2 with qcow-stream-tool, which doesn't support compressed clusters
# (Qcow_stream.Compressed_unsupported), nor the extended L2 feature (unknown incompatible_features).
# The test starts passing, and fails because of xfail_strict, once xapi can import such images.
IMPORT_NOT_SUPPORTED = pytest.mark.xfail(
    raises=SSHCommandFailed,
    reason="xapi's qcow-stream-tool cannot import compressed QCOW2 images",
)

@pytest.mark.usefixtures("lvm_sr", "qcow2_only")
@pytest.mark.thick_provisioned
class TestLVMSRCompressedQCOW2:
    @EXTENDED_L2
    def test_compressed_vdi_read_write(self, storage_test_vm: VM, lvm_sr: SR, image_format: ImageFormat,
                                       interrupt_shield: InterruptShield, extended_l2: bool) -> None:
        compressed_vdi_read_write(storage_test_vm, lvm_sr, image_format, interrupt_shield, extended_l2=extended_l2)

    @EXTENDED_L2
    def test_compressed_image_scan(self, storage_test_vm: VM, lvm_sr: SR, interrupt_shield: InterruptShield,
                                   extended_l2: bool) -> None:
        compressed_image_scan(storage_test_vm, lvm_sr, interrupt_shield, extended_l2=extended_l2)

    @IMPORT_NOT_SUPPORTED
    @EXTENDED_L2
    def test_compressed_image_import(self, storage_test_vm: VM, lvm_sr: SR, interrupt_shield: InterruptShield,
                                     extended_l2: bool) -> None:
        compressed_image_import(storage_test_vm, lvm_sr, interrupt_shield, extended_l2=extended_l2)

    def test_compressed_vdi_export(self, storage_test_vm: VM, lvm_sr: SR, interrupt_shield: InterruptShield) -> None:
        compressed_vdi_export(storage_test_vm, lvm_sr, interrupt_shield)

    @pytest.mark.parametrize("vdi_op", ["snapshot", "clone"])
    def test_coalesce_compressed_base(self, storage_test_vm: VM, vdi_on_lvm_sr: VDI, vdi_op: CoalesceOperation,
                                      interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        coalesce_integrity(storage_test_vm, vdi_on_lvm_sr, vdi_op, interrupt_shield, image_format,
                           compress_base=True)

    def test_internal_snapshot_image_scan(self, lvm_sr: SR, interrupt_shield: InterruptShield) -> None:
        internal_snapshot_image_scan(lvm_sr, interrupt_shield)
