from __future__ import annotations

import pytest

import concurrent.futures

from lib import config
from lib.commands import SSHCommandFailed
from lib.common import MAX_VDI_SIZE, GiB, InterruptShield, KiB, MiB, wait_for
from lib.fistpoint import FistPoint
from lib.host import Host
from lib.sr import SR
from lib.vdi import VDI, ImageFormat
from lib.vm import VM
from tests.storage.storage import (
    StreamSpan,
    install_randstream,
    partially_populate_device,
    validate_partially_populated_device,
)

def live_resize_sizes(image_format: ImageFormat) -> tuple[int, int]:
    vdi_size = min(config.volume_size(image_format), MAX_VDI_SIZE[image_format] - GiB)
    return vdi_size, vdi_size + GiB

def assert_lv_matches_dm(host: Host, vdi: VDI, image_format: ImageFormat) -> None:
    path = vdi.image_path(image_format)
    lv_size = host.lv_size(path)
    vg, lv = path.split('/')[-2:]
    dm_table = host.ssh(f"dmsetup table {vg.replace('-', '--')}-{lv.replace('-', '--')}")
    dm_size = sum(int(line.split()[1]) for line in dm_table.splitlines()) * 512
    assert dm_size == lv_size

def check_resized_vdi(vm: VM, vdi: VDI, size: int, image_format: ImageFormat) -> None:
    assert vdi.get_virtual_size() == size
    assert not vdi.is_paused(), f"{vdi} left paused"
    host = vdi.sr.main_host()
    path = vdi.image_path(image_format)
    utilisation = int(vdi.param_get('physical-utilisation'))
    if vdi.sr.is_lvm():
        lv_size = host.lv_size(path)
        assert lv_size == utilisation
        # thick, or thin and attached: inflated
        assert lv_size >= size
        assert_lv_matches_dm(vm.host, vdi, image_format)
    else:
        journal = f'/run/sr-mount/{vdi.sr.uuid}/.journal-{vdi.uuid}'
        assert not host.file_exists(journal), f"resize journal of {vdi} left behind"
        assert int(host.ssh(f'stat -c %s {path}')) == utilisation

def wait_for_guest_disk(vm: VM, dev: str) -> None:
    # vbd-plug returns before the guest creates the disk
    wait_for(lambda: vm.ssh_with_result(f'test -b {dev}').returncode == 0, f"Wait for {dev} in the guest")

def guest_disk_size(vm: VM, dev: str) -> int:
    return int(vm.ssh(f'cat /sys/block/{dev.removeprefix("/dev/")}/size')) * 512

def wait_for_guest_disk_size(vm: VM, dev: str, size: int) -> None:
    # no rescan nor reboot needed: the guest is notified by the PV backend
    wait_for(lambda: guest_disk_size(vm, dev) == size, "Wait for the guest to see the disk size",
             timeout_secs=30, retry_delay_secs=1)

def guest_dmesg_lines(vm: VM) -> int:
    return len(vm.ssh('dmesg').splitlines())

def guest_io_errors(vm: VM, dmesg_lines: int) -> str:
    return vm.ssh(f'dmesg | tail -n +{dmesg_lines + 1} | grep -i "I/O error"', check=False)

def attach_populated_vdi(vm: VM, sr: SR, image_format: ImageFormat, vdi_size: int,
                         interrupt_shield: InterruptShield, *, cbt: bool = False) -> tuple[VDI, str, list[StreamSpan]]:
    """Span 1 is left empty, for the guest writer."""
    with interrupt_shield() as defer:
        vdi = sr.create_vdi('live-resize-VDI-test', image_format=image_format, virtual_size=vdi_size)
        defer(lambda: vdi.destroy())
    if cbt:
        vdi.enable_cbt()
    with interrupt_shield() as defer:
        vbd = vm.connect_vdi(vdi)
        defer(lambda: vm.disconnect_vdi(vdi) if vdi in vm.vdis else None)
    dev = f'/dev/{vbd.param_get("device")}'
    wait_for_guest_disk(vm, dev)
    spans = partially_populate_device(vm, dev, vdi_size, image_format, skip_spans=[1])
    return vdi, dev, spans

def write_new_area(vm: VM, dev: str, old_size: int, new_size: int, image_format: ImageFormat) -> StreamSpan:
    """Write and validate the area added by a resize, up to its end."""
    size = min(new_size - old_size, config.write_volume_cap(image_format))
    span = StreamSpan(position=new_size - size, size=size)
    span.generate(vm, dev, seed=2000)
    span.validate(vm, dev)
    return span

GUEST_WRITER_DIR = '/tmp/live-resize-writer'

def guest_writer_span(spans: list[StreamSpan]) -> StreamSpan:
    # span 1, which attach_populated_vdi() left empty
    return StreamSpan(position=spans[1].position, size=min(spans[1].size, 16 * MiB))

def guest_writer_running(vm: VM, pid: str) -> bool:
    # not just the PID, which a reboot may have reused
    return vm.ssh_with_result(f'grep -qs bg_process /proc/{pid}/cmdline').returncode == 0

def guest_writer_loops(vm: VM, pid: str) -> int:
    d = GUEST_WRITER_DIR
    # the writer writes `errors` when it ends
    assert guest_writer_running(vm, pid) or vm.file_exists(f'{d}/errors'), \
        f"the guest writer died:\n{vm.ssh(f'cat {d}/log {d}/out', check=False)}"
    return int(vm.ssh(f'cat {d}/loops 2>/dev/null || echo 0'))

def run_guest_writer(vm: VM, dev: str, span: StreamSpan, interrupt_shield: InterruptShield) -> str:
    """Return the PID of the writer."""
    d = GUEST_WRITER_DIR
    args = f'--position {span.position} --size {span.size} {dev}'
    with interrupt_shield() as defer:
        vm.ssh(f'rm -rf {d} && mkdir {d}')
        # a seed per loop, validated against its checksum: a loop whose writes are lost leaves the stream
        # of the previous loop, valid on its own. The output of failed loops goes to `log`.
        # write then rename, so that the counters are never read half-written
        pid = vm.start_background_process(
            f'loops=0; errors=0; while [ ! -e {d}/stop ]; do'
            f' randstream -v generate -P --seed $loops {args} > {d}/out 2>&1'
            f' && sum=$(sed -n "s/^checksum: //p" {d}/out)'
            f' && sync && echo 3 > /proc/sys/vm/drop_caches'
            f' && randstream validate -P --expected-checksum "$sum" {args} >> {d}/out 2>&1'
            f' || {{ errors=$((errors + 1)); echo "seed $loops:" >> {d}/log; cat {d}/out >> {d}/log; }};'
            f' loops=$((loops + 1)); echo $loops > {d}/tmp && mv {d}/tmp {d}/loops;'
            f' done; echo $errors > {d}/tmp && mv {d}/tmp {d}/errors'
        )
        # the VM may have been shut down, or rebooted, before the teardown
        defer(lambda: end_guest_writer(vm, pid) if vm.is_running() else None)
    wait_for(lambda: guest_writer_loops(vm, pid) > 0, "Wait for the guest writer to start")
    return pid

def end_guest_writer(vm: VM, pid: str) -> bool:
    """Stop the writer after its loop, or kill it after 1 min, and wait for it to be gone. False if killed."""
    if not guest_writer_running(vm, pid):
        return True
    vm.ssh(f'touch {GUEST_WRITER_DIR}/stop')
    try:
        wait_for(lambda: not guest_writer_running(vm, pid), "Wait for the guest writer to stop", timeout_secs=60)
        return True
    except TimeoutError:
        # stop it first, so that it doesn't start another randstream once its children are killed
        vm.ssh(f'kill -STOP {pid}; pkill -9 -P {pid}; kill -9 {pid}')
        wait_for(lambda: not guest_writer_running(vm, pid)
                 and vm.ssh_with_result('pgrep -x randstream').returncode != 0,
                 "Wait for the guest writer to be killed")
        return False

def stop_guest_writer(vm: VM, pid: str) -> None:
    """Fail if a loop failed, after one more full loop."""
    d = GUEST_WRITER_DIR
    loops = guest_writer_loops(vm, pid)
    wait_for(lambda: guest_writer_loops(vm, pid) > loops + 1, "Wait for the guest writer to go on")
    assert end_guest_writer(vm, pid), f"the guest writer didn't stop:\n{vm.ssh(f'cat {d}/log {d}/out', check=False)}"
    errors = int(vm.ssh(f'cat {d}/errors'))
    assert errors == 0, f"{errors} failed loops in the guest writer:\n{vm.ssh(f'cat {d}/log')}"
    vm.ssh(f'rm -rf {d}')

def span_blocks(span: StreamSpan, block_size: int) -> set[int]:
    return set(range(span.position // block_size, (span.position + span.size - 1) // block_size + 1))

def start_vm(vm: VM, host: Host, interrupt_shield: InterruptShield) -> None:
    with interrupt_shield() as defer:
        vm.start(on=host.uuid)
        defer(lambda: vm.shutdown(verify=True, force_if_fails=True) if not vm.is_halted() else None)
    vm.wait_for_vm_running_and_ssh_up()
    install_randstream(vm)

def import_running_vm(host: Host, vm_ref: str, sr: SR, interrupt_shield: InterruptShield) -> VM:
    with interrupt_shield() as defer:
        vm = host.import_vm(vm_ref, sr_uuid=sr.uuid)
        defer(lambda: vm.destroy(verify=True))
    start_vm(vm, host, interrupt_shield)
    return vm

def live_resize_integrity(vm: VM, sr: SR, image_format: ImageFormat, interrupt_shield: InterruptShield, *,
                          cbt: bool = False, reboot: bool = False) -> None:
    """Grow a VDI attached to the running `vm` while the guest writes to it."""
    vdi_size, new_size = live_resize_sizes(image_format)

    vdi, dev, spans = attach_populated_vdi(vm, sr, image_format, vdi_size, interrupt_shield, cbt=cbt)
    assert guest_disk_size(vm, dev) == vdi_size
    validate_partially_populated_device(vm, dev, spans)
    writer_span = guest_writer_span(spans)
    snapshot_before = None
    if cbt:
        with interrupt_shield() as defer:
            snapshot_before = vdi.snapshot()
            defer(lambda: snapshot_before.destroy())

    dmesg_lines = guest_dmesg_lines(vm)
    writer = run_guest_writer(vm, dev, writer_span, interrupt_shield)

    vdi.resize(new_size, online=True)

    check_resized_vdi(vm, vdi, new_size, image_format)
    wait_for_guest_disk_size(vm, dev, new_size)
    stop_guest_writer(vm, writer)
    validate_partially_populated_device(vm, dev, spans)

    new_span = write_new_area(vm, dev, vdi_size, new_size, image_format)
    validate_partially_populated_device(vm, dev, spans)
    assert guest_io_errors(vm, dmesg_lines) == ''

    if snapshot_before is not None:
        with interrupt_shield() as defer:
            snapshot_after = vdi.snapshot()
            defer(lambda: snapshot_after.destroy())
        block_size = 64 * KiB
        changed = snapshot_before.list_changed_blocks(snapshot_after)
        # SM doesn't mark the grown area as changed: only the writes are
        assert changed == span_blocks(writer_span, block_size) | span_blocks(new_span, block_size)

    if reboot:
        vm.reboot(verify=True)
        assert guest_disk_size(vm, dev) == new_size
        validate_partially_populated_device(vm, dev, spans + [new_span])

    host = sr.main_host()
    path = vdi.image_path(image_format)
    inflated = host.lv_size(path) if sr.is_thin_lvm() else None
    vm.disconnect_vdi(vdi)
    vdi.check_image(image_format)
    if inflated is not None:
        deflated = host.lv_size(path)
        assert deflated == int(vdi.param_get('physical-utilisation'))
        # QCOW2 images aren't deflated: SM takes the size of the LV as their physical size
        if image_format == 'vhd':
            assert deflated < inflated

def live_resize_refused(vm: VM, sr: SR, image_format: ImageFormat, interrupt_shield: InterruptShield) -> None:
    """Growing a VDI attached to the running `vm` without `online`, and shrinking it, are refused."""
    vdi_size, new_size = live_resize_sizes(image_format)
    vdi, dev, spans = attach_populated_vdi(vm, sr, image_format, vdi_size, interrupt_shield)

    # refused by xapi (VDI_IN_USE), before SM
    with pytest.raises(SSHCommandFailed) as excinfo:
        vdi.resize(new_size)
    assert 'this VDI is in use by some other operation' in excinfo.value.stdout
    with pytest.raises(SSHCommandFailed) as excinfo:
        vdi.resize(vdi_size - MiB, online=True)
    assert 'VDI Invalid size' in excinfo.value.stdout

    assert vdi.get_virtual_size() == vdi_size
    assert not vdi.is_paused(), f"{vdi} left paused"
    assert guest_disk_size(vm, dev) == vdi_size
    validate_partially_populated_device(vm, dev, spans)
    spans[1].generate(vm, dev, seed=2000)
    spans[1].validate(vm, dev)

def live_resize_paused_vm(vm: VM, sr: SR, image_format: ImageFormat, interrupt_shield: InterruptShield) -> None:
    """Grow a VDI of a VM started paused, before its PV frontend connects. `vm` must be halted."""
    vdi_size, new_size = live_resize_sizes(image_format)

    with interrupt_shield() as defer:
        vdi = sr.create_vdi('live-resize-VDI-test', image_format=image_format, virtual_size=vdi_size)
        defer(lambda: vdi.destroy())
    with interrupt_shield() as defer:
        vbd = vm.connect_vdi(vdi)
        defer(lambda: vm.disconnect_vdi(vdi))

    with interrupt_shield() as defer:
        vm.start()
        defer(lambda: vm.shutdown(verify=True, force_if_fails=True) if not vm.is_halted() else None)
    vm.wait_for_vm_running_and_ssh_up()
    dev = f'/dev/{vbd.param_get("device")}'
    install_randstream(vm)
    spans = partially_populate_device(vm, dev, vdi_size, image_format)
    vm.shutdown(verify=True)

    vm.start(paused=True)
    assert vm.is_paused()
    vdi.resize(new_size, online=True)
    check_resized_vdi(vm, vdi, new_size, image_format)
    vm.unpause()
    vm.wait_for_vm_running_and_ssh_up()

    assert guest_disk_size(vm, dev) == new_size
    validate_partially_populated_device(vm, dev, spans)
    write_new_area(vm, dev, vdi_size, new_size, image_format)
    vm.shutdown(verify=True)
    vdi.check_image(image_format)

def live_resize_refused_during_migration(vm: VM, sr: SR, image_format: ImageFormat,
                                         interrupt_shield: InterruptShield, dest_host: Host,
                                         dest_sr: SR | None = None) -> None:
    """`vm` runs on another host than `dest_host`; without `dest_sr`, `sr` is shared and `vm` live migrated."""
    vdi_size, new_size = live_resize_sizes(image_format)
    operation = 'pool_migrate' if dest_sr is None else 'migrate_send'

    def destroy_vdi(name: str) -> None:
        # a storage migration replaces the VDI with a new one on `dest_sr`
        for s in [sr] if dest_sr is None else [sr, dest_sr]:
            for uuid in s.vdi_uuids(managed=True, name_label=name):
                VDI(uuid, sr=s).destroy()

    # not attach_populated_vdi(): its cleanups would act on the VDI replaced by a storage migration
    with interrupt_shield() as defer:
        vdi = sr.create_vdi('live-resize-VDI-test', image_format=image_format, virtual_size=vdi_size)
        vdi_name = vdi.name()
        defer(lambda: destroy_vdi(vdi_name))
    with interrupt_shield() as defer:
        vbd = vm.connect_vdi(vdi)
        # the migration renews the VDI objects of the VM
        defer(lambda: vm.disconnect_vdi(next(v for v in vm.vdis if v.name() == vdi_name)))
    dev = f'/dev/{vbd.param_get("device")}'
    wait_for_guest_disk(vm, dev)
    spans = partially_populate_device(vm, dev, vdi_size, image_format)

    error = None
    with concurrent.futures.ThreadPoolExecutor() as executor:
        migration = executor.submit(vm.migrate, dest_host, dest_sr)
        wait_for(lambda: operation in vm.param_get('current-operations') or migration.done(),
                 "Wait for the migration to start", retry_delay_secs=1)
        try:
            vdi.resize(new_size, online=True)
        except SSHCommandFailed as e:
            error = e.stdout
        # a live migration of a small VM can end before the resize reaches SM
        migration_ended = migration.done() or operation not in vm.param_get('current-operations')
        migration.result()
    if error is None and migration_ended:
        pytest.skip(f"the {operation} ended before the resize reached SM")
    assert error is not None, f"resize accepted during {operation}"
    assert 'VDI resize failed' in error
    assert f'{operation} in progress' in error

    vdi = next(v for v in vm.vdis if v.name() == vdi_name)
    assert vm.is_running_on_host(dest_host)
    if dest_sr is not None:
        assert vdi.sr.uuid == dest_sr.uuid
    assert vdi.get_virtual_size() == vdi_size
    # after a storage migration, the GC of the destination SR may coalesce the VDI, and pause it meanwhile
    wait_for(lambda: not vdi.is_paused(), f"Wait for {vdi} not paused")
    assert guest_disk_size(vm, dev) == vdi_size
    validate_partially_populated_device(vm, dev, spans)

# the first and last fist points of the inflate done by a live resize on LVM: the journal is undone from either
LVM_INFLATE_FISTPOINTS = [
    'LVHDRT_inflate_after_create_journal',
    'LVHDRT_inflate_after_setSizePhys',
]

def live_resize_failure(vm: VM, sr: SR, image_format: ImageFormat, interrupt_shield: InterruptShield,
                        fistpoint: str) -> None:
    """Fail a live resize at `fistpoint`, then retry it. LVM only. Needs `LVHDRT_exit` enabled on the host of the SR."""
    vdi_size, new_size = live_resize_sizes(image_format)

    vdi, dev, spans = attach_populated_vdi(vm, sr, image_format, vdi_size, interrupt_shield)
    writer_span = guest_writer_span(spans)
    dmesg_lines = guest_dmesg_lines(vm)

    def check_guest(size: int, writer: str) -> None:
        wait_for_guest_disk_size(vm, dev, size)
        stop_guest_writer(vm, writer)
        validate_partially_populated_device(vm, dev, spans)
        assert guest_io_errors(vm, dmesg_lines) == ''

    writer = run_guest_writer(vm, dev, writer_span, interrupt_shield)
    with FistPoint(sr.main_host(), fistpoint), pytest.raises(SSHCommandFailed) as excinfo:
        vdi.resize(new_size, online=True)
    assert 'SR_BACKEND_FAILURE_203' in excinfo.value.stdout and fistpoint in excinfo.value.stdout, \
        f"the resize didn't fail at {fistpoint}"
    assert vdi.get_virtual_size() == vdi_size
    assert not vdi.is_paused(), f"{vdi} left paused"
    assert_lv_matches_dm(vm.host, vdi, image_format)
    check_guest(vdi_size, writer)
    vdi.check_image(image_format, attached=True)

    # on LVM, SM first undoes the inflate journal of the failure, while the guest writes
    writer = run_guest_writer(vm, dev, writer_span, interrupt_shield)
    vdi.resize(new_size, online=True)
    lvs = sr.main_host().lvs(f'VG_XenStorage-{sr.uuid}')
    assert not [lv for lv in lvs if lv.startswith(f'inflate_{vdi.uuid}')], "inflate journal left behind"
    check_resized_vdi(vm, vdi, new_size, image_format)
    check_guest(new_size, writer)

    write_new_area(vm, dev, vdi_size, new_size, image_format)
    validate_partially_populated_device(vm, dev, spans)
    vm.disconnect_vdi(vdi)
    vdi.check_image(image_format)
