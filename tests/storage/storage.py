from __future__ import annotations

import pytest

import logging
import time
from dataclasses import dataclass

from lib import config
from lib.commands import SSHCommandFailed
from lib.common import InterruptShield, MiB, PackageManagerEnum, strtobool, wait_for
from lib.host import Host
from lib.snapshot import Snapshot
from lib.sr import SR
from lib.vdi import VDI, ImageFormat
from lib.vm import VM
from tests.storage.qcow2_compression import (
    assert_image_is_sane,
    assert_written_uncompressed,
    compress_vdi_image,
    create_compressed_image,
    image_path,
    is_lvm_sr,
    opened_image,
    pattern_generate_cmd,
    pattern_sha256,
    qemu_img_check,
    sha256_cmd,
)

from typing import Literal, NamedTuple

def try_to_create_sr_with_missing_device(sr_type: str, label: str, host: Host) -> None:
    try:
        host.sr_create(sr_type, label, {}, verify=True)
    except SSHCommandFailed as e:
        assert e.stdout == (
            'Error code: SR_BACKEND_FAILURE_90\nError parameters: , '
            + 'The request is missing the device parameter,'
        ), 'Bad error, current: {}'.format(e.stdout)
        return
    assert False, 'SR creation should not have succeeded!'

def cold_migration_then_come_back(vm: VM, prov_host: Host, dest_host: Host, dest_sr: SR,
                                  image_format: ImageFormat, *, compress: bool = False) -> None:
    """
    Storage migration of a shutdown VM, then migrate it back.

    With `compress`, the data VDI is a QCOW2 image made of compressed clusters.
    """
    prov_sr = vm.get_sr()
    vdi_name = None
    integrity_check = not vm.is_windows
    dev = ""
    spans: list[StreamSpan] = []

    if compress and not integrity_check:
        pytest.skip("compressed images are only tested with integrity checks (no Windows VM)")
    if integrity_check:
        # the vdi will be destroyed with the vm
        vdi = prov_sr.create_vdi(virtual_size=config.volume_size(image_format))
        vdi_name = vdi.name()
        vbd = vm.connect_vdi(vdi)
        vm.start()
        vm.wait_for_vm_running_and_ssh_up()
        install_randstream(vm)
        dev = f'/dev/{vbd.param_get("device")}'
        if compress:
            require_linux_vm(vm)
        spans = partially_populate_device(vm, dev, config.volume_size(image_format), image_format,
                                          pattern_spans=[0, 2] if compress else [])
        validate_partially_populated_device(vm, dev, spans)
        vm.shutdown(verify=True)
        if compress:
            compress_vdi_image(prov_host, vdi)
            vm.start(on=prov_host.uuid)
            vm.wait_for_vm_running_and_ssh_up()
            validate_partially_populated_device(vm, dev, spans)
            vm.shutdown(verify=True)

    assert vm.is_halted()

    # Move the VM to another host of the pool
    vm.migrate(dest_host, dest_sr)
    wait_for(lambda: vm.all_vdis_on_sr(dest_sr), "Wait for all VDIs on destination SR")

    # Start VM to make sure it works
    vm.start(on=dest_host.uuid)
    vm.wait_for_os_booted()
    if integrity_check:
        vm.wait_for_vm_running_and_ssh_up()
        validate_partially_populated_device(vm, dev, spans)
    vm.shutdown(verify=True)

    # Migrate it back to the provenance SR
    vm.migrate(prov_host, prov_sr)
    wait_for(lambda: vm.all_vdis_on_sr(prov_sr), "Wait for all VDIs back on provenance SR")

    # Start VM to make sure it works
    vm.start(on=prov_host.uuid)
    vm.wait_for_os_booted()
    if integrity_check:
        vm.wait_for_vm_running_and_ssh_up()
        validate_partially_populated_device(vm, dev, spans)
    vm.shutdown(verify=True)

    if vdi_name is not None:
        vm.destroy_vdi_by_name(vdi_name)

def live_storage_migration_then_come_back(vm: VM, prov_host: Host, dest_host: Host, dest_sr: SR,
                                          image_format: ImageFormat, *, compress: bool = False) -> None:
    """
    Live storage migration of a VM, then migrate it back.

    With `compress`, the data VDI is a QCOW2 image made of compressed clusters.
    """
    prov_sr = vm.get_sr()
    vdi_name = None
    integrity_check = not vm.is_windows
    dev = ""
    spans: list[StreamSpan] = []
    vbd = None
    vdi: VDI | None = None

    if compress and not integrity_check:
        pytest.skip("compressed images are only tested with integrity checks (no Windows VM)")
    if integrity_check:
        vdi = prov_sr.create_vdi(virtual_size=config.volume_size(image_format))
        vdi_name = vdi.name()
        vbd = vm.connect_vdi(vdi)

    # start VM
    vm.start(on=prov_host.uuid)
    vm.wait_for_os_booted()
    if integrity_check:
        vm.wait_for_vm_running_and_ssh_up()
        install_randstream(vm)
        assert vbd is not None
        dev = f'/dev/{vbd.param_get("device")}'
        if compress:
            require_linux_vm(vm)
        spans = partially_populate_device(vm, dev, config.volume_size(image_format), image_format,
                                          pattern_spans=[0, 2] if compress else [])
        validate_partially_populated_device(vm, dev, spans)
        if compress:
            # the image can only be rewritten while the VDI is detached
            vm.shutdown(verify=True)
            assert vdi is not None
            compress_vdi_image(prov_host, vdi)
            vm.start(on=prov_host.uuid)
            vm.wait_for_vm_running_and_ssh_up()
            validate_partially_populated_device(vm, dev, spans)

    # Move the VM to another host of the pool
    vm.migrate(dest_host, dest_sr)
    wait_for(lambda: vm.all_vdis_on_sr(dest_sr), "Wait for all VDIs on destination SR")
    wait_for(lambda: vm.is_running_on_host(dest_host), "Wait for VM to be running on destination host")
    if integrity_check:
        validate_partially_populated_device(vm, dev, spans)

    # Migrate it back to the provenance SR
    vm.migrate(prov_host, prov_sr)
    wait_for(lambda: vm.all_vdis_on_sr(prov_sr), "Wait for all VDIs back on provenance SR")
    wait_for(lambda: vm.is_running_on_host(prov_host), "Wait for VM to be running on provenance host")
    if integrity_check:
        validate_partially_populated_device(vm, dev, spans)

    vm.shutdown(verify=True)

    if vdi_name is not None:
        vm.destroy_vdi_by_name(vdi_name)

def vdi_is_open(vdi: VDI) -> bool:
    sr = vdi.sr

    get_sr_ref = f"""
import sys
import XenAPI

def get_xapi_session():
    session = XenAPI.xapi_local()
    try:
        session.xenapi.login_with_password('root', '', '', 'xcp-ng-tests session')
    except Exception as e:
        raise Exception('Cannot get XAPI session: {{}}'.format(e))
    return session

session = get_xapi_session()
try:
    sr_ref = session.xenapi.SR.get_by_uuid(\"{sr.uuid}\")
finally:
    session.xenapi.logout()
print(sr_ref)
"""

    master = sr.pool.master
    return strtobool(master.call_plugin('on-slave', 'is_open', {
        'vdiUuid': vdi.uuid,
        'srRef': master.execute_script(get_sr_ref, shebang='python')
    }))


def install_randstream(vm: VM) -> None:
    BASE_URL = 'https://github.com/xcp-ng/randstream/releases/download'
    VERSION = '0.6.1'
    CHECKSUM = {
        'Linux': '2aef357cfdfed09d6492cfb60ab145f304abd7ccda9b77d47e15a9048c1a6eee',
        'FreeBSD': '645c007393be939d75d95388b1d0e41e0e1217e8a88057284916b638a61c690d',
    }
    TARGET_TRIPLE = {
        'Linux': 'x86_64-unknown-linux-musl',
        'FreeBSD': 'x86_64-unknown-freebsd',
    }
    version = vm.ssh('randstream --version', check=False)
    if f'randstream {VERSION}' == version:
        logging.debug("randstream is already installed")
        return
    logging.debug("Installing randstream")
    if vm.is_windows:
        raise ValueError("Windows is not currently supported")
    else:
        os_name = vm.ssh('uname -s')
        assert os_name in CHECKSUM, f"{os_name} is not currently supported"
        tt = TARGET_TRIPLE[os_name]
        cs = CHECKSUM[os_name]
        fn = '/tmp/randstream.tgz'
        vm.ssh(f"echo '{cs}  -' > {fn}.sum && wget -nv {BASE_URL}/{VERSION}/randstream-{VERSION}-{tt}.tar.gz -O - | tee {fn} | sha256sum -c {fn}.sum && tar -xzf {fn} -C /usr/bin/ ./randstream")  # noqa: E501
        vm.ssh(f"rm -f {fn} {fn}.sum")

def randstream(vm: VM, args: str) -> str:
    """
    Run randstream on the VM and return the checksum.

    The args string should contain the command and arguments to pass to randstream,
    e.g. "generate /dev/xvdb".
    """
    output = vm.ssh(f'randstream -v {args}')
    for line in output.splitlines():
        if line.startswith('checksum: '):
            return line.split(": ")[1].strip()
    raise Exception(f"Could not find the checksum in the randstream output:\n{output}")

CoalesceOperation = Literal['snapshot', 'clone']

def reconnect_vdi(vm: VM, vdi: VDI) -> str:
    """Plug again a VDI unplugged with `vm.disconnect_vdi()`, and return its new device path."""
    vbd = vm.connect_vdi(vdi)
    return f'/dev/{vbd.param_get("device")}'

def coalesce_integrity(vm: VM, vdi: VDI, vdi_op: CoalesceOperation, interrupt_shield: InterruptShield,
                       image_format: ImageFormat, *, compress_base: bool = False) -> None:
    """
    Check the data integrity of a VDI after the coalesce following a snapshot or a clone.

    With `compress_base`, the data written before the snapshot/clone is stored in compressed
    QCOW2 clusters: the GC has to coalesce over a compressed parent.
    """
    vdi_size = vdi.get_virtual_size()
    if compress_base:
        require_linux_vm(vm)
    with interrupt_shield() as defer:
        vbd = vm.connect_vdi(vdi)
        defer(lambda: vm.disconnect_vdi(vdi))

    dev = f'/dev/{vbd.param_get("device")}'
    # generate at the start, in the middle and the end of the disk
    # when compressing, spans 0 and 2 are compressible while span 3 stays random (stored uncompressed)
    spans = partially_populate_device(vm, dev, vdi_size, image_format, 4, skip_spans=[1],
                                      pattern_spans=[0, 2] if compress_base else [])
    # make sure we can read that exact data before the snapshot/clone
    validate_partially_populated_device(vm, dev, spans)
    if compress_base:
        vm.disconnect_vdi(vdi)
        compress_vdi_image(vm.host, vdi)
        dev = reconnect_vdi(vm, vdi)
        validate_partially_populated_device(vm, dev, spans)
    with interrupt_shield() as defer:
        match vdi_op:
            case 'clone': new_vdi = vdi.clone()
            case 'snapshot': new_vdi = vdi.snapshot()
        defer(lambda: new_vdi.destroy() if new_vdi is not None else None)

    # add some data in a non-used place (span 1), and overwrite an already used one (span 2)
    spans[1].generate(vm, dev, seed=1)
    spans[2].generate(vm, dev, seed=2)

    # make sure we can validate that data before the coalesce
    spans[1].validate(vm, dev)
    spans[2].validate(vm, dev)

    # trigger the coalesce
    vdi.wait_for_coalesce(new_vdi.destroy)
    new_vdi = None

    # verify the data is still as expected
    validate_partially_populated_device(vm, dev, spans)

    if compress_base:
        # the coalesced image must still be consistent. Depending on the coalesce direction,
        # the untouched compressed clusters may remain or have been copied uncompressed.
        vm.disconnect_vdi(vdi)
        with opened_image(vm.host, vdi) as path:
            check = assert_image_is_sane(vm.host, path)
            logging.info(f"Coalesced image: {check.get('compressed-clusters', 0)} compressed clusters")
        dev = reconnect_vdi(vm, vdi)
        validate_partially_populated_device(vm, dev, spans)

XVACompression = Literal['none', 'gzip', 'zstd']

class TempLargeDir(NamedTuple):
    host: Host
    path: str

def xva_export_import(source_vm: VM, compression: XVACompression, temp_large_dir: TempLargeDir,
                      interrupt_shield: InterruptShield, image_format: ImageFormat, *,
                      with_snapshot: bool = False) -> None:
    # clone the vm, so we can resize the disk without affecting the vm from the fixture
    with interrupt_shield() as defer:
        vm = source_vm.clone()
        defer(lambda: vm.destroy() if vm is not None else None)

    sr = vm.vdis[0].sr
    # we can't shrink a volume
    volume_size = max(vm.vdis[0].get_virtual_size(), config.volume_size(image_format))
    vm.vdis[0].resize(volume_size)
    # The resulting volume size is a multiple of the block size. Store the actual VDI size, so we can make comparisons
    # later in the test
    volume_size = vm.vdis[0].get_virtual_size()
    # The tests using this function are using specific fixtures to create the VM on the expected SR
    # In consequence, we can't use the storage_test_vm, so we have to start the VM explicitly and install randstream
    vm.start()
    vm.wait_for_vm_running_and_ssh_up()
    install_randstream(vm)

    root_partition_size = vm.grow_root_partition()
    if root_partition_size is not None:
        stream_size = min(root_partition_size // 2, config.write_volume_cap(image_format))
    else:
        stream_size = 500 * MiB

    file_size = (stream_size // 3) // 32768 * 32768
    checksum1 = randstream(vm, f'generate --size {file_size} /root/data1')
    randstream(vm, f'validate --expected-checksum {checksum1} /root/data1')

    if with_snapshot:
        with interrupt_shield() as defer:
            snap1 = vm.snapshot()
            defer(lambda: snap1.destroy())

    checksum2 = randstream(vm, f'generate --size {file_size} /root/data2')
    randstream(vm, f'validate --expected-checksum {checksum2} /root/data2')

    if with_snapshot:
        with interrupt_shield() as defer:
            snap2 = vm.snapshot()
            defer(lambda: snap2.destroy())

    checksum3 = randstream(vm, f'generate --size {file_size} /root/data3')
    randstream(vm, f'validate --expected-checksum {checksum3} /root/data3')

    vm.shutdown(verify=True)

    xva_path = f'{temp_large_dir.path}/{vm.uuid}.xva'
    with interrupt_shield() as defer:
        defer(lambda: temp_large_dir.host.ssh(f'rm -f {xva_path}'))
        vm.export(xva_path, compression, host=temp_large_dir.host)
    # check that the zero blocks are not part of the result. Most of the data is from the random stream, so
    # compression has little effect. We just take into account the system size
    size_mb = int(temp_large_dir.host.ssh(f'du -sm --apparent-size {xva_path}').split()[0])
    min_size = stream_size / MiB
    max_size = (stream_size + volume_size / 1000) * 1.1 / MiB + 200
    assert min_size < size_mb < max_size, (
        f"unexpected xva size {size_mb}MiB, was expected to be between {min_size}MiB and {max_size}MiB"
    )

    # destroy the source vm to free some space to re-import the image
    vm.destroy()
    vm = None

    with interrupt_shield() as defer:
        imported_vm = temp_large_dir.host.import_vm(xva_path, sr.uuid)
        defer(lambda: imported_vm.destroy())
    assert imported_vm.vdis[0].get_virtual_size() == volume_size

    imported_vm.start()
    imported_vm.wait_for_vm_running_and_ssh_up()
    randstream(imported_vm, f'validate --expected-checksum {checksum1} /root/data1')
    randstream(imported_vm, f'validate --expected-checksum {checksum2} /root/data2')
    randstream(imported_vm, f'validate --expected-checksum {checksum3} /root/data3')

def vdi_export_import(vm: VM, sr: SR, image_format: ImageFormat, temp_large_dir: TempLargeDir,
                      interrupt_shield: InterruptShield) -> None:
    with interrupt_shield() as defer:
        vdi_src: VDI | None = sr.create_vdi(image_format=image_format,
                                            virtual_size=config.volume_size(image_format))
        defer(lambda: vdi_src.destroy() if vdi_src is not None else None)

    with interrupt_shield() as defer:
        vbd = vm.connect_vdi(vdi_src)
        defer(lambda: vm.disconnect_vdi(vdi_src) if vdi_src is not None and vdi_src.uuid in vm.vdis else None)
    dev = f'/dev/{vbd.param_get("device")}'

    spans = partially_populate_device(vm, dev, config.volume_size(image_format), image_format)
    validate_partially_populated_device(vm, dev, spans)
    vm.disconnect_vdi(vdi_src)

    image_path = f'{temp_large_dir.path}/{vdi_src.uuid}.{image_format}'
    with interrupt_shield() as defer:
        defer(lambda: temp_large_dir.host.ssh(f'rm -f {image_path}'))
        temp_large_dir.host.xe('vdi-export', {'uuid': vdi_src.uuid, 'filename': image_path, 'format': image_format})
    vdi_src.destroy()
    vdi_src = None

    # check that the zero blocks are not part of the result
    size_mb = int(temp_large_dir.host.ssh(f'du -sm --apparent-size {image_path}').split()[0])
    total_span_size_mib = sum(span.size for span in spans) // MiB
    assert total_span_size_mib < size_mb < total_span_size_mib * 1.1, f"unexpected image size: {size_mb}"
    with interrupt_shield() as defer:
        vdi_dest = sr.create_vdi(image_format=image_format, virtual_size=config.volume_size(image_format))
        defer(lambda: vdi_dest.destroy())

    temp_large_dir.host.xe('vdi-import', {'uuid': vdi_dest.uuid, 'filename': image_path, 'format': image_format})
    with interrupt_shield() as defer:
        vbd = vm.connect_vdi(vdi_dest)
        defer(lambda: vm.disconnect_vdi(vdi_dest))
    dev = f'/dev/{vbd.param_get("device")}'

    validate_partially_populated_device(vm, dev, spans)

def full_vdi_write(vm: VM, vdi: VDI, interrupt_shield: InterruptShield) -> None:
    vdi.get_virtual_size()
    with interrupt_shield() as defer:
        vbd = vm.connect_vdi(vdi)
        defer(lambda: vm.disconnect_vdi(vdi))

    dev = f'/dev/{vbd.param_get("device")}'
    install_randstream(vm)

    checksum = randstream(vm, f'generate {dev}')
    randstream(vm, f'validate --expected-checksum {checksum} {dev}')

@dataclass
class StreamSpan:
    position: int
    size: int
    checksum: str | None = None

    def generate(self, vm: VM, dev: str, seed: int | None = None) -> str:
        """
        Generate random data for this span and return its checksum.

        Args:
            vm: Virtual machine to run randstream on
            dev: Device path (e.g., '/dev/xvdb')
            seed: Optional seed for deterministic generation. If not provided,
                  caller must ensure seed is passed explicitly.

        Returns:
            Checksum of generated data as string
        """
        seed_str = f'--seed {seed}' if seed is not None else ''
        self.checksum = randstream(
            vm, f'generate {seed_str} --position {self.position} --size {self.size} {dev}'.strip()
        )
        return self.checksum

    def validate(self, vm: VM, dev: str) -> None:
        """
        Validate random data for this span.

        Args:
            vm: Virtual machine to run randstream on
            dev: Device path (e.g., '/dev/xvdb')

        If checksum is set, validates against the expected checksum.
        Otherwise, the stream itself contains checksums for each chunk
        and will be validated using those internal checksums.
        """
        expected_flags = f'--expected-checksum {self.checksum}' if self.checksum is not None else ''
        randstream(vm, f'validate {expected_flags} --position {self.position} --size {self.size} {dev}')

@dataclass
class PatternSpan(StreamSpan):
    """
    A span filled with a highly compressible pattern, instead of random data.

    Its content is the `pattern_offset`..`pattern_offset + size` slice of the pattern of the
    seed it was generated with, so that the checksum is known without reading the device.
    """
    seed: int | None = None
    pattern_offset: int = 0

    def generate(self, vm: VM, dev: str, seed: int | None = None) -> str:
        assert seed is not None, "a pattern span needs a seed"
        assert self.pattern_offset == 0, "only a whole pattern span can be generated"
        vm.ssh(pattern_generate_cmd(seed, self.size, dev, self.position))
        self.seed = seed
        self.checksum = pattern_sha256(seed, self.size)
        return self.checksum

    def validate(self, vm: VM, dev: str) -> None:
        assert self.checksum is not None
        actual = vm.ssh(sha256_cmd(dev, self.position, self.size)).split()[0]
        assert actual == self.checksum, f"unexpected content in {dev} at {self.position} (size {self.size})"

    def split(self, position: int, size: int) -> tuple[PatternSpan, PatternSpan]:
        """
        Return the parts of this span before and after `position`..`position + size`.

        Used to keep validating what remains of the pattern after a part of it was overwritten.
        """
        assert self.seed is not None
        assert self.position < position and position + size < self.position + self.size
        head_size = position - self.position
        tail_offset = self.pattern_offset + head_size + size
        tail_size = self.position + self.size - position - size
        head = PatternSpan(self.position, head_size, pattern_sha256(self.seed, head_size, self.pattern_offset),
                           self.seed, self.pattern_offset)
        tail = PatternSpan(position + size, tail_size, pattern_sha256(self.seed, tail_size, tail_offset),
                           self.seed, tail_offset)
        return head, tail

def require_linux_vm(vm: VM) -> None:
    # PatternSpan relies on GNU coreutils or busybox `dd` flags
    if vm.ssh('uname -s') != 'Linux':
        pytest.skip("compressible data generation requires a Linux VM")

def compute_span_layout(dev_size: int, total_size: int, num_spans: int, block_size: int) -> list[tuple[int, int]]:
    """
    Compute the positions and sizes of spans across a device.

    Spans are distributed such that the first span starts at 0 and the last
    span ends at dev_size. Positions are computed right-to-left: each span's
    start is rounded UP to the nearest multiple of align so the span sits
    entirely within its slot. Bytes skipped by rounding are carried leftward
    to the previous span, which absorbs them in its budget.

    When total_size equals dev_size, spans are contiguous and cover the full
    device with no gaps. When total_size is less than dev_size, spans are
    evenly spread across the device with gaps between them.

    Args:
        dev_size: Total device size in bytes
        total_size: Total number of bytes to write across all spans.
                    Use dev_size for full device coverage, or a smaller value
                    to leave gaps between spans.
        num_spans: Number of spans to create
        block_size: Block size in bytes to align span starts to.
                    All span starts are rounded up to the nearest multiple of align.
                    Bytes skipped by the rounding are carried to the previous span.

    Returns:
        List of (position, size) tuples, one per span.
        Spans are guaranteed to:
        - Not overlap
        - Have first span starting at position 0
        - Have last span ending at dev_size
        - Sum of span sizes equals total_size
    """
    per_span = total_size // num_spans
    result: list[tuple[int, int]] = []
    # Seed the remainder into the last span so it is distributed via carry
    carry = total_size % num_spans
    end = dev_size
    for i in range(num_spans - 1, -1, -1):
        budget = per_span + carry
        if i == 0:
            # First span always starts at 0; any leftover space before the
            # next span becomes a gap (partial coverage only)
            start = 0
            size = min(budget, end)
        else:
            # Round start UP: this may shrink the span relative to budget;
            # the trimmed bytes are carried left to the previous span
            ideal_start = end - budget
            start = ((ideal_start + block_size - 1) // block_size) * block_size
            size = end - start
        carry = budget - size
        result.append((start, size))
        end = start
    result.reverse()
    assert sum(s for _, s in result) == total_size
    return result


def partially_populate_device(vm: VM, dev_path: str, dev_size: int, image_format: ImageFormat,
                              num_spans: int = 3, skip_spans: list[int] = [],
                              pattern_spans: list[int] = []) -> list[StreamSpan]:
    """
    Generate random data in multiple spans across a device.

    Creates num_spans spans of random data distributed across the device.
    Spans are positioned such that first span starts at 0 and last span
    ends at dev_size, with middle spans evenly distributed in between.

    ASCII visualization of span distribution:

    For num_spans=3:
        Device:  [======================================]
        Span 0:  [****]
        Span 1:                  [****]
        Span 2:                                    [****]
        Gap:     gap1            gap2                gap3

    For num_spans=4 with skip_spans=[1]:
        Device:  [================================================]
        Span 0:  [**]
        Span 1:               [  ]
        Span 2:                              [**]
        Span 3:                                                [**]

    Args:
        vm: Virtual machine to run randstream on
        dev_path: Device path (e.g., '/dev/xvdb')
        dev_size: Total device size in bytes
        image_format: Image format the test runs on (resolves --write-volume-cap)
        num_spans: Number of spans to create (default: 3)
        skip_spans: List of span indices to skip (no data generated).
                   Skipped spans still exist in returned list with checksum=None.
                   (default: [])
        pattern_spans: List of span indices filled with a highly compressible pattern
                       instead of random data (see PatternSpan). (default: [])
               Span alignment is controlled by the --write-volume-align pytest option.

    Returns:
        List of StreamSpan objects representing the generated spans.
    """
    logging.info(f"Generate {dev_path} content")
    total_size = min(dev_size, config.write_volume_cap(image_format))

    # Validate skip_spans
    assert all(0 <= i < num_spans for i in skip_spans), \
        f"Invalid span index in skip_spans: must be 0 <= i < {num_spans}"
    assert all(0 <= i < num_spans for i in pattern_spans), \
        f"Invalid span index in pattern_spans: must be 0 <= i < {num_spans}"

    layout = compute_span_layout(dev_size, total_size, num_spans, config.write_volume_align)
    spans: list[StreamSpan] = []
    for i, (position, size) in enumerate(layout):
        span = PatternSpan(position=position, size=size) if i in pattern_spans \
            else StreamSpan(position=position, size=size)
        if i not in skip_spans:
            span.generate(vm, dev_path, seed=1000 + i)
        spans.append(span)

    return spans

def validate_partially_populated_device(vm: VM, dev: str, spans: list[StreamSpan]) -> None:
    logging.info(f"Validate {dev} content")
    for span in spans:
        if span.checksum is not None:
            span.validate(vm, dev)


def vdi_on_boot_reset(vm: VM, interrupt_shield: InterruptShield) -> None:
    """
    Apply the `on-boot: reset` parameter on the first VDI of the VM, and check
    whether the VDI contents are actually reset when starting up the VM.
    """
    vdi = vm.vdis[0]
    with interrupt_shield() as defer:
        vdi.param_set("on-boot", "reset")
        defer(lambda: vdi.param_set("on-boot", "persist"))

    vm.start()
    vm.wait_for_os_booted()

    tmp_file = f"/dummy-{int(time.time())}.tmp"
    vm.ssh_touch_file(tmp_file)
    assert vm.file_exists(tmp_file)

    vm.reboot(verify=True)
    assert not vm.file_exists(tmp_file)

    vm.shutdown()


# Tests of compressed QCOW2 images.
# Compressed images are small and are built in the dom0: keep them reasonably sized.
COMPRESSED_VDI_SIZE = 256 * MiB
COMPRESSED_DATA_SIZE = 64 * MiB
# room for the compressed COMPRESSED_DATA_SIZE pattern (a few hundred KiB), not for the data written later
COMPRESSED_LV_SIZE = 8 * MiB

def vdi_physical_utilisation(vdi: VDI) -> int:
    return int(vdi.param_get('physical-utilisation'))

def compressed_vdi_read_write(vm: VM, sr: SR, image_format: ImageFormat, interrupt_shield: InterruptShield, *,
                              extended_l2: bool) -> None:
    """
    Compress the image of a populated VDI, then read and partially overwrite its compressed clusters.

    The overwrites are not aligned on clusters, so that tapdisk has to merge new data with
    the decompressed content of the clusters.
    """
    require_linux_vm(vm)
    vdi_size = config.volume_size(image_format)
    with interrupt_shield() as defer:
        vdi = sr.create_vdi(virtual_size=vdi_size)
        defer(lambda: vdi.destroy())
    with interrupt_shield() as defer:
        vbd = vm.connect_vdi(vdi)
        defer(lambda: vm.disconnect_vdi(vdi) if vdi in vm.vdis else None)
    dev = f'/dev/{vbd.param_get("device")}'

    # mix of compressible spans (0 and 2) and random ones (1 and 3)
    spans = partially_populate_device(vm, dev, vdi_size, image_format, 4, pattern_spans=[0, 2])
    validate_partially_populated_device(vm, dev, spans)
    vm.disconnect_vdi(vdi)

    check = compress_vdi_image(vm.host, vdi, extended_l2=extended_l2)
    logging.info(f"{check['compressed-clusters']} compressed clusters out of {check['allocated-clusters']}")
    if not is_lvm_sr(vdi):
        # On a file SR, the utilisation is the size of the file, which is a lot smaller now
        written = sum(span.size for span in spans)
        compressible = spans[0].size + spans[2].size
        utilisation = vdi_physical_utilisation(vdi)
        assert utilisation < written - compressible // 2, \
            f"utilisation {utilisation} does not reflect the compression of {compressible} bytes"

    dev = reconnect_vdi(vm, vdi)
    validate_partially_populated_device(vm, dev, spans)

    # Overwrite, with unaligned writes, a part of each compressible span: with random data
    # for span 0, with another pattern for span 2.
    new_spans: list[StreamSpan] = []
    for index, new_span, seed in (
        (0, StreamSpan(spans[0].position + spans[0].size // 3 + 4097, spans[0].size // 3 + 513), 10),
        (2, PatternSpan(spans[2].position + spans[2].size // 4 + 1, spans[2].size // 2 + 12345), 11),
    ):
        old_span = spans[index]
        assert isinstance(old_span, PatternSpan)
        new_span.generate(vm, dev, seed=seed)
        new_spans.extend(old_span.split(new_span.position, new_span.size))
        new_spans.append(new_span)
    new_spans.extend((spans[1], spans[3]))
    validate_partially_populated_device(vm, dev, new_spans)

    # check the image once written by tapdisk, and that the data survives a new attach
    vm.disconnect_vdi(vdi)
    with opened_image(vm.host, vdi) as path:
        assert_written_uncompressed(path, check, assert_image_is_sane(vm.host, path))
    dev = reconnect_vdi(vm, vdi)
    validate_partially_populated_device(vm, dev, new_spans)

def compressed_image_scan(vm: VM, sr: SR, interrupt_shield: InterruptShield, *, extended_l2: bool) -> None:
    """
    Put a compressed QCOW2 image in the SR, unknown to XAPI, and let `sr-scan` discover it.
    """
    require_linux_vm(vm)
    host = sr.pool.master
    vdi = VDI(host.ssh('uuidgen'), sr=sr)
    path = image_path(vdi)
    with interrupt_shield() as defer:
        if is_lvm_sr(vdi):
            lv_name = path.split('/')[-1]
            vg = path.split('/')[-2]
            # An LV barely larger than the compressed image, as a user copying it would do: new data is
            # appended to the image uncompressed, SM has to inflate the LV before tapdisk writes.
            host.ssh(f'lvcreate -y -n {lv_name} -L {COMPRESSED_LV_SIZE}B {vg}')
            # if the VDI is introduced by the scan, destroying it removes the LV
            defer(lambda: host.ssh(f'lvremove -f {path}', check=False))
        else:
            defer(lambda: host.ssh(f'rm -f {path}'))
        defer(lambda: vdi.destroy() if host.xe('vdi-list', {'uuid': vdi.uuid}, minimal=True) else None)
        with opened_image(host, vdi):
            check = create_compressed_image(host, path, COMPRESSED_VDI_SIZE, COMPRESSED_DATA_SIZE, seed=20,
                                            extended_l2=extended_l2)

    sr.scan()
    assert host.xe('vdi-list', {'uuid': vdi.uuid}, minimal=True) == vdi.uuid, \
        f"the compressed image was not discovered by sr-scan on {sr}"
    assert vdi.get_virtual_size() == COMPRESSED_VDI_SIZE
    assert vdi.get_image_format() in (None, 'qcow2')
    utilisation = vdi_physical_utilisation(vdi)
    assert utilisation > 0
    if not is_lvm_sr(vdi):
        assert utilisation < COMPRESSED_DATA_SIZE // 4, \
            f"utilisation {utilisation} does not reflect the compression of {COMPRESSED_DATA_SIZE} bytes"

    with interrupt_shield() as defer:
        vbd = vm.connect_vdi(vdi)
        defer(lambda: vm.disconnect_vdi(vdi) if vdi in vm.vdis else None)
    dev = f'/dev/{vbd.param_get("device")}'
    data = PatternSpan(0, COMPRESSED_DATA_SIZE, pattern_sha256(20, COMPRESSED_DATA_SIZE), seed=20)
    data.validate(vm, dev)

    # write over the start of the compressed data, and in the unallocated area
    new_data = StreamSpan(4097, MiB)
    new_data.generate(vm, dev, seed=21)
    _, tail = data.split(new_data.position, new_data.size)
    head = PatternSpan(0, 4097, pattern_sha256(20, 4097), seed=20)
    # more than COMPRESSED_LV_SIZE, so that the LV of an LVM SR has to grow
    after = PatternSpan(COMPRESSED_DATA_SIZE + 3 * MiB, 2 * COMPRESSED_LV_SIZE)
    after.generate(vm, dev, seed=22)
    validate_partially_populated_device(vm, dev, [head, new_data, tail, after])

    vm.disconnect_vdi(vdi)
    with opened_image(host, vdi) as path:
        assert_written_uncompressed(path, check, assert_image_is_sane(host, path))

def compressed_image_import(vm: VM, sr: SR, interrupt_shield: InterruptShield, *, extended_l2: bool) -> None:
    """Import a compressed QCOW2 image with `vdi-import format=qcow2`."""
    require_linux_vm(vm)
    host = sr.pool.master
    with interrupt_shield() as defer:
        src = host.ssh('mktemp /var/tmp/qcow2-compression-XXXXXX.qcow2')
        defer(lambda: host.ssh(f'rm -f {src}'))
    create_compressed_image(host, src, COMPRESSED_VDI_SIZE, COMPRESSED_DATA_SIZE, seed=30, extended_l2=extended_l2)

    with interrupt_shield() as defer:
        vdi = sr.create_vdi(virtual_size=COMPRESSED_VDI_SIZE, image_format='qcow2')
        defer(lambda: vdi.destroy())
    host.xe('vdi-import', {'uuid': vdi.uuid, 'filename': src, 'format': 'qcow2'})
    assert vdi.get_virtual_size() == COMPRESSED_VDI_SIZE

    with opened_image(host, vdi) as path:
        # XAPI may store the data uncompressed: report it, it changes what the test covers
        check = assert_image_is_sane(host, path)
        logging.info(f"Imported image: {check.get('compressed-clusters', 0)} compressed clusters")

    with interrupt_shield() as defer:
        vbd = vm.connect_vdi(vdi)
        defer(lambda: vm.disconnect_vdi(vdi) if vdi in vm.vdis else None)
    dev = f'/dev/{vbd.param_get("device")}'
    PatternSpan(0, COMPRESSED_DATA_SIZE, pattern_sha256(30, COMPRESSED_DATA_SIZE), seed=30).validate(vm, dev)

def compressed_vdi_export(vm: VM, sr: SR, interrupt_shield: InterruptShield) -> None:
    """Export a VDI made of compressed clusters, as raw and as QCOW2, and check the result in the dom0."""
    require_linux_vm(vm)
    host = sr.pool.master
    with interrupt_shield() as defer:
        vdi = sr.create_vdi(virtual_size=COMPRESSED_VDI_SIZE, image_format='qcow2')
        defer(lambda: vdi.destroy())
    with interrupt_shield() as defer:
        vbd = vm.connect_vdi(vdi)
        defer(lambda: vm.disconnect_vdi(vdi) if vdi in vm.vdis else None)
    dev = f'/dev/{vbd.param_get("device")}'
    spans: list[StreamSpan] = [
        PatternSpan(0, 32 * MiB + 1234),
        StreamSpan(64 * MiB + 512, 16 * MiB),
        PatternSpan(COMPRESSED_VDI_SIZE - 32 * MiB, 32 * MiB),
    ]
    for seed, span in enumerate(spans, start=40):
        span.generate(vm, dev, seed=seed)
    # randstream checksums are not plain sha256: read what the VM sees, to compare with the export
    expected = [vm.ssh(sha256_cmd(dev, span.position, span.size)).split()[0] for span in spans]
    for span, checksum in zip(spans, expected):
        if isinstance(span, PatternSpan):
            assert checksum == span.checksum
    vm.disconnect_vdi(vdi)
    compress_vdi_image(host, vdi)

    with interrupt_shield() as defer:
        tmpdir = host.ssh('mktemp -d /var/tmp/qcow2-compression-XXXXXX')
        defer(lambda: host.ssh(f'rm -rf {tmpdir}'))
    raw = f'{tmpdir}/export.raw'
    qcow2 = f'{tmpdir}/export.qcow2'
    host.xe('vdi-export', {'uuid': vdi.uuid, 'filename': raw, 'format': 'raw'})
    host.xe('vdi-export', {'uuid': vdi.uuid, 'filename': qcow2, 'format': 'qcow2'})

    assert int(host.ssh(f'stat -c %s {raw}')) == COMPRESSED_VDI_SIZE
    for span, checksum in zip(spans, expected):
        actual = host.ssh(sha256_cmd(raw, span.position, span.size)).split()[0]
        assert actual == checksum, f"unexpected raw export content at {span.position} (size {span.size})"
    assert_image_is_sane(host, qcow2)
    host.ssh(f'qemu-img compare -f raw -F qcow2 {raw} {qcow2}')

def internal_snapshot_image_scan(sr: SR, interrupt_shield: InterruptShield) -> None:
    """
    An image with an internal snapshot is not supported (qcow2_helper refuses it).

    Putting one in the SR must not prevent `sr-scan` from working, nor break the other VDIs.
    """
    host = sr.pool.master
    with interrupt_shield() as defer:
        other_vdi = sr.create_vdi(virtual_size=COMPRESSED_VDI_SIZE, image_format='qcow2')
        defer(lambda: other_vdi.destroy())

    vdi = VDI(host.ssh('uuidgen'), sr=sr)
    path = image_path(vdi)
    with interrupt_shield() as defer:
        if is_lvm_sr(vdi):
            lv_name = path.split('/')[-1]
            vg = path.split('/')[-2]
            host.ssh(f'lvcreate -y -n {lv_name} -L {COMPRESSED_VDI_SIZE + 16 * MiB}B {vg}')
            defer(lambda: host.ssh(f'lvremove -f {path}', check=False))
        else:
            defer(lambda: host.ssh(f'rm -f {path}'))
        defer(lambda: vdi.destroy() if host.xe('vdi-list', {'uuid': vdi.uuid}, minimal=True) else None)
        with opened_image(host, vdi):
            create_compressed_image(host, path, COMPRESSED_VDI_SIZE, COMPRESSED_DATA_SIZE, seed=50,
                                    internal_snapshot=True)

    with opened_image(host, vdi):
        res = host.ssh(f'/opt/xensource/libexec/qcow2_helper allocated -f {path}', check=False,
                       simple_output=False)
        assert res.returncode != 0, "qcow2_helper is expected to refuse an image with an internal snapshot"
        assert 'internal snapshot' in res.stdout

    # the SR must stay usable, whatever SM decides for the unsupported image
    sr.scan()
    assert host.xe('vdi-list', {'uuid': other_vdi.uuid}, minimal=True) == other_vdi.uuid
    new_vdi = sr.create_vdi(virtual_size=COMPRESSED_VDI_SIZE, image_format='qcow2')
    new_vdi.destroy()
