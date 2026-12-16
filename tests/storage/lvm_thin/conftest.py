from __future__ import annotations

import pytest

import logging

from lib.host import Host
from lib.sr import SR
from lib.vdi import ImageFormat
from lib.vm import VM

from typing import Generator

# own package, so that lvm_sr and lvm_thin_sr never use the disk at the same time

# online_vdi_resize skips the tests before the SR is created
@pytest.fixture(scope='package')
def lvm_thin_sr(online_vdi_resize: None,
                host: Host,
                unused_512B_disks: dict[Host, list[Host.BlockDeviceInfo]],
                image_format: ImageFormat
                ) -> Generator[SR, None, None]:
    """A thin provisioned LVM SR on first host."""
    sr_disk = unused_512B_disks[host][0].path
    sr = host.sr_create('lvm', "LVM-thin-local-SR-test",
                        {'device': sr_disk,
                         'allocation': 'thin',
                         'preferred-image-formats': image_format})
    # SM copies the allocation of the device-config into the sm-config of the SR
    assert sr.is_thin_lvm()
    yield sr
    # teardown
    sr.destroy()

@pytest.fixture(scope='module')
def vm_on_lvm_thin_sr(host: Host, lvm_thin_sr: SR, vm_ref: str) -> Generator[VM, None, None]:
    vm = host.import_vm(vm_ref, sr_uuid=lvm_thin_sr.uuid)
    yield vm
    # teardown
    logging.info("<< Destroy VM")
    vm.destroy(verify=True)
