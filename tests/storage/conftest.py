from __future__ import annotations

import pytest

import logging

from lib import config
from lib.common import randid
from lib.host import Host
from lib.vdi import ImageFormat
from lib.vm import VM
from tests.storage import TempLargeDir, install_randstream

from typing import Any, Generator

def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # modify ordering so that ext is always tested first,
    # before more complex storage drivers
    for item in reversed(list(items)):
        if "_ext_" in item.path.name:
            items.remove(item)
            items.insert(0, item)

@pytest.fixture()
def qcow2_only(image_format: ImageFormat) -> None:
    """Skip the test unless it runs on the QCOW2 image format."""
    if image_format != 'qcow2':
        pytest.skip("only relevant for the QCOW2 image format")

@pytest.fixture(scope='module')
def storage_test_vm(host: Host, unix_vm: VM) -> Generator[VM, None, None]:
    """
    A running VM to plug VDIs of the SRs under test into.

    It must run on the master (`host`), where the local SRs under test are created.
    """
    vm = unix_vm
    # Only a VM reused with --vm=<uuid> can already be running
    if not vm.is_running():
        vm.start(on=host.uuid)
    assert vm.is_running_on_host(host), (
        f"VM {vm.uuid} must run on the master {host}, where the local SRs under test are"
    )
    vm.wait_for_vm_running_and_ssh_up()
    install_randstream(vm)
    yield vm

@pytest.fixture()
def temp_large_dir(host: Host) -> Generator[TempLargeDir, None, None]:
    """Create a temporary directory on a large (NFS) disk on the primary host"""
    temp_id = randid()
    nfs_conf = config.sr_device_config("NFS_DEVICE_CONFIG")
    if 'serverpath' in nfs_conf or 'server' in nfs_conf:
        mount_path = f'/mnt/nfs_{temp_id}'
        host.ssh(f'mkdir -p {mount_path}')
        path = f'{mount_path}/temp_large_dir_{temp_id}'
        server = nfs_conf["server"]
        if ':' in server:
            server = f'[{server}]'
        host.ssh(f'mount -t nfs {server}:{nfs_conf["serverpath"]} {mount_path}')
        host.ssh(f'mkdir {path}')
        yield TempLargeDir(host, path)
        host.ssh(f'rm -rf {path}')
        host.ssh(f'umount {mount_path}')
        host.ssh(f'rmdir {mount_path}')
    else:
        logging.warning("No NFS configuration found, using /tmp")
        path = f'/tmp/temp_large_dir_{temp_id}'
        host.ssh(f'mkdir {path}')
        yield TempLargeDir(host, path)
        host.ssh(f'rm -rf {path}')
