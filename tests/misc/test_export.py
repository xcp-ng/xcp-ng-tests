import pytest

import logging

from packaging import version

from lib.common import InterruptShield
from lib.host import Host
from lib.vm import VM

from typing import Literal

# Requirements:
# From --hosts parameter:
# - host: a XCP-ng host with an unused disk to store the exported VM
# From --vm parameter:
# - A VM to import and export

def export_test(host: Host, vm: VM, filepath: str, compress: Literal['none', 'gzip', 'zstd'],
                interrupt_shield: InterruptShield) -> None:
    with interrupt_shield() as defer:
        vm.export(filepath, compress)
        defer(lambda: host.ssh(f'rm -f {filepath}', check=False))
    assert host.file_exists(filepath)

    def check_file_type(expected: str) -> None:
        assert host.ssh(f'file --mime-type -b {filepath}') == expected

    if compress == 'none':
        check_file_type('application/x-tar')
    elif compress == 'gzip':
        if host.xcp_version > version.parse("8.3"):
            check_file_type('application/gzip')
        else:
            check_file_type('application/x-gzip')
    elif compress == 'zstd':
        if host.xcp_version > version.parse("8.3"):
            check_file_type('application/zstd')
        else:
            check_file_type('application/octet-stream')
    else:
        assert False, 'Unsupported compress mode'

    with interrupt_shield() as defer:
        vm2 = host.import_vm(filepath)
        defer(lambda: vm2.destroy())
    vm2.start()
    vm2.wait_for_os_booted()
    vm2.shutdown(verify=True)

@pytest.mark.small_vm # run on a small VM to test the functions
@pytest.mark.big_vm # and also on a really big VM ideally to make sure it scales
@pytest.mark.xfail_on_xcpng_9_0("TBD file command is missing")
class TestExport:
    def test_export_zstd(self, host: Host, formatted_and_mounted_ext4_disk: str, imported_vm: VM,
                         interrupt_shield: InterruptShield) -> None:
        filepath = formatted_and_mounted_ext4_disk + '/test-export-zstd.xva'
        export_test(host, imported_vm, filepath, 'zstd', interrupt_shield)

    def test_export_gzip(self, host: Host, formatted_and_mounted_ext4_disk: str, imported_vm: VM,
                         interrupt_shield: InterruptShield) -> None:
        filepath = formatted_and_mounted_ext4_disk + '/test-export-gzip.xva'
        export_test(host, imported_vm, filepath, 'gzip', interrupt_shield)

    def test_export_uncompressed(self, host: Host, formatted_and_mounted_ext4_disk: str, imported_vm: VM,
                                 interrupt_shield: InterruptShield) -> None:
        filepath = formatted_and_mounted_ext4_disk + '/test-export-uncompressed.xva'
        export_test(host, imported_vm, filepath, 'none', interrupt_shield)
