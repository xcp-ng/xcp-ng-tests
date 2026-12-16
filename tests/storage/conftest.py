from __future__ import annotations

import pytest

import logging

from lib import config
from lib.common import MAX_VDI_SIZE, randid, skip_if_package_older_than
from lib.host import Host
from lib.vdi import ImageFormat
from lib.vm import VM
from tests.storage import install_randstream

from typing import Any, Generator

def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # modify ordering so that ext is always tested first,
    # before more complex storage drivers
    for item in reversed(list(items)):
        if "_ext_" in item.path.name:
            items.remove(item)
            items.insert(0, item)

@pytest.fixture(scope='module')
def storage_test_vm(running_unix_vm: VM) -> Generator[VM, None, None]:
    install_randstream(running_unix_vm)
    yield running_unix_vm

# test builds with live resize; replace with the first released versions
LIVE_RESIZE_MIN_VERSIONS = {
    'sm': '3.2.12-25.3.0.resizeonline.17',
    'blktap': '3.55.5-12.4.0.resizeonline.8',
    'xapi-core': '26.1.23-2.1.0.resizeonline.1',
}

@pytest.fixture(scope='session')
def online_vdi_resize(host: Host, image_format: ImageFormat) -> None:
    """Skip the live resize tests before their SR and VMs are set up."""
    if image_format not in MAX_VDI_SIZE:
        pytest.skip(f"the live resize tests don't support {image_format} images")
    for h in host.pool.hosts:
        for package, version in LIVE_RESIZE_MIN_VERSIONS.items():
            skip_if_package_older_than(h, package, version)
    if 'VDI_RESIZE_ONLINE' not in host.xe('sm-list', {'params': 'features'}, minimal=True):
        pytest.skip("no SM driver advertises VDI_RESIZE_ONLINE")

@pytest.fixture()
def temp_large_dir(host: Host) -> Generator[str, None, None]:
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
        yield path
        host.ssh(f'rm -rf {path}')
        host.ssh(f'umount {mount_path}')
        host.ssh(f'rmdir {mount_path}')
    else:
        logging.warning("No NFS configuration found, using /tmp")
        path = f'/tmp/temp_large_dir_{temp_id}'
        host.ssh(f'mkdir {path}')
        yield path
        host.ssh(f'rm -rf {path}')
