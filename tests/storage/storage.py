from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from lib import config
from lib.commands import SSHCommandFailed
from lib.common import InterruptShield, MiB, PackageManagerEnum, strtobool, wait_for, wait_for_not
from lib.fistpoint import FistPoint
from lib.host import Host
from lib.snapshot import Snapshot
from lib.sr import SR
from lib.vdi import VDI, ImageFormat
from lib.vm import VM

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
                                  image_format: ImageFormat) -> None:
    """ Storage migration of a shutdown VM, then migrate it back. """
    prov_sr = vm.get_sr()
    vdi_name = None
    integrity_check = not vm.is_windows
    dev = ""
    spans: list[StreamSpan] = []

    if integrity_check:
        # the vdi will be destroyed with the vm
        vdi = prov_sr.create_vdi(virtual_size=config.volume_size(image_format))
        vdi_name = vdi.name()
        vbd = vm.connect_vdi(vdi)
        vm.start()
        vm.wait_for_vm_running_and_ssh_up()
        install_randstream(vm)
        dev = f'/dev/{vbd.param_get("device")}'
        spans = partially_populate_device(vm, dev, config.volume_size(image_format), image_format)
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
                                          image_format: ImageFormat) -> None:
    prov_sr = vm.get_sr()
    vdi_name = None
    integrity_check = not vm.is_windows
    dev = ""
    spans: list[StreamSpan] = []
    vbd = None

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
        spans = partially_populate_device(vm, dev, config.volume_size(image_format), image_format)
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

def coalesce_integrity(vm: VM, vdi: VDI, vdi_op: CoalesceOperation, interrupt_shield: InterruptShield,
                       image_format: ImageFormat) -> None:
    vdi_size = vdi.get_virtual_size()
    with interrupt_shield() as defer:
        vbd = vm.connect_vdi(vdi)
        defer(lambda: vm.disconnect_vdi(vdi))

    dev = f'/dev/{vbd.param_get("device")}'
    # generate at the start, in the middle and the end of the disk
    spans = partially_populate_device(vm, dev, vdi_size, image_format, 4, skip_spans=[1])
    # make sure we can read that exact data before the snapshot/clone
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
                              num_spans: int = 3, skip_spans: list[int] = []) -> list[StreamSpan]:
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
               Span alignment is controlled by the --write-volume-align pytest option.

    Returns:
        List of StreamSpan objects representing the generated spans.
    """
    logging.info(f"Generate {dev_path} content")
    total_size = min(dev_size, config.write_volume_cap(image_format))

    # Validate skip_spans
    assert all(0 <= i < num_spans for i in skip_spans), \
        f"Invalid span index in skip_spans: must be 0 <= i < {num_spans}"

    layout = compute_span_layout(dev_size, total_size, num_spans, config.write_volume_align)
    spans: list[StreamSpan] = []
    for i, (position, size) in enumerate(layout):
        span = StreamSpan(position=position, size=size)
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


def vdi_on_boot_reset_during_leaf_coalesce(vm: VM, sr: SR, interrupt_shield: InterruptShield) -> None:
    """
    Set `on-boot: reset` on a VDI while the GC is about to leaf-coalesce it,
    then start the VM.

    The GC checks on-boot when it picks a leaf-coalesce candidate, and merges
    the leaf into its parent later. If on-boot=reset is set in between, the VDI
    can be left without a parent, and vdi_epoch_begin fails at VM start. The
    LVHDRT_coaleaf_delay_3 fistpoint makes the GC sleep 30 s just before the
    merge, which is when on-boot is set here.
    """
    delay_fist = "LVHDRT_coaleaf_delay_3"
    gc_host = sr.main_host()

    with interrupt_shield() as defer:
        # A new VDI has no parent: after the merge, it would have none left.
        vdi = sr.create_vdi()
        defer(vdi.destroy)
        vm.connect_vdi(vdi)
        defer(lambda: vm.disconnect_vdi(vdi))

    snapshot = vdi.snapshot()
    with FistPoint(gc_host, "GCLoop_no_pause"), FistPoint(gc_host, delay_fist):
        # The base left by the snapshot now has one child, the VDI: the GC,
        # started by the deletion, will leaf-coalesce it.
        snapshot.destroy()

        def gc_paused_before_merging_vdi() -> bool:
            if sr.param_get("other-config", key=delay_fist, accept_unknown_key=True) != "active":
                return False
            # Make sure the GC is paused on this VDI, not on another candidate.
            res = gc_host.ssh_with_result(f"grep -q 'Leaf-coalescing {vdi.uuid[:8]}' /var/log/SMlog")
            return res.returncode == 0
        wait_for(gc_paused_before_merging_vdi, "Wait for the GC to pause before leaf-coalescing the VDI",
                 timeout_secs=10 * 60)

        with interrupt_shield() as defer:
            vdi.param_set("on-boot", "reset")
            defer(lambda: vdi.param_set("on-boot", "persist"))

        wait_for(lambda: sr.param_get("other-config", key=delay_fist, accept_unknown_key=True) is None,
                 "Wait for the GC to resume")
    wait_for_not(sr.is_gc_running, "Wait for the GC to finish", timeout_secs=10 * 60)

    # Fails in vdi_epoch_begin if the VDI was merged into its parent.
    vm.start()
    try:
        vm.wait_for_os_booted()
    finally:
        vm.shutdown(verify=True)
