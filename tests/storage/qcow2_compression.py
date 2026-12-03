"""
Helpers to put compressed QCOW2 images on file-based (EXT) and LVM-based SRs.

XCP-ng never writes compressed clusters itself, but users can bring compressed
images (vdi-import, or an image copied into the SR followed by an sr-scan).
These helpers produce such images on the host so that the storage stack (SM,
qcow2_helper, tapdisk, the GC) can be exercised on them.
"""
from __future__ import annotations

import hashlib
import json
import logging
import shlex
from contextlib import contextmanager

from lib.common import MiB, randid
from lib.host import Host
from lib.vdi import VDI

from typing import Any, Generator, Iterator

def pattern_line(seed: int) -> str:
    """The line repeated by a compressible span (without its trailing newline)."""
    return f'xcp-ng qcow2 compression test pattern {seed:08d}'

def _pattern_chunks(seed: int, size: int, offset: int) -> Iterator[bytes]:
    line = (pattern_line(seed) + '\n').encode()
    # about 1 MiB worth of whole lines, so that consecutive chunks keep the pattern going
    chunk = line * (MiB // len(line))
    # the pattern is periodic: start in the first line, at the right place
    start = offset % len(line)
    remaining = size
    while remaining > 0:
        piece = chunk[start:start + remaining]
        start = 0
        remaining -= len(piece)
        yield piece

def pattern_sha256(seed: int, size: int, offset: int = 0) -> str:
    """sha256 of the bytes `offset`..`offset + size` of the `yes <pattern_line(seed)>` output."""
    h = hashlib.sha256()
    for piece in _pattern_chunks(seed, size, offset):
        h.update(piece)
    return h.hexdigest()

def pattern_generate_cmd(seed: int, size: int, dev: str, position: int = 0) -> str:
    """
    Shell command writing `size` bytes of a highly compressible pattern at `position` in `dev`.

    Works with GNU coreutils and busybox (no alignment constraint on position and size).
    """
    return (
        f'yes {shlex.quote(pattern_line(seed))} | head -c {size} | '
        f'dd of={dev} bs=1M iflag=fullblock oflag=seek_bytes seek={position} conv=notrunc,fsync 2>/dev/null'
    )

def sha256_cmd(dev: str, position: int, size: int) -> str:
    """Shell command printing the sha256 of `size` bytes read at `position` in `dev`."""
    return f'dd if={dev} bs=1M iflag=skip_bytes skip={position} 2>/dev/null | head -c {size} | sha256sum'

def vg_name(vdi: VDI) -> str:
    return f'VG_XenStorage-{vdi.sr.uuid}'

def is_lvm_sr(vdi: VDI) -> bool:
    return vdi.sr.pool.master.xe('sr-param-get', {'uuid': vdi.sr.uuid, 'param-name': 'type'}) == 'lvm'

def image_path(vdi: VDI) -> str:
    """Path of the QCOW2 image of a VDI on an EXT or LVM SR."""
    if is_lvm_sr(vdi):
        return f'/dev/{vg_name(vdi)}/QCOW2-{vdi.uuid}'
    return f'/var/run/sr-mount/{vdi.sr.uuid}/{vdi.uuid}.qcow2'

@contextmanager
def lv_activated(host: Host, lv_path: str) -> Generator[None, None, None]:
    """Activate an LV for the duration of the block, restoring its previous activation state."""
    active = host.ssh(f'lvs --noheadings -o lv_active {lv_path}').strip() == 'active'
    if not active:
        host.ssh(f'lvchange -ay {lv_path}')
    try:
        yield
    finally:
        if not active:
            host.ssh(f'lvchange -an {lv_path}')

@contextmanager
def opened_image(host: Host, vdi: VDI) -> Generator[str, None, None]:
    """Give the path of the image of a VDI, ready to be read or written from the host."""
    path = image_path(vdi)
    if is_lvm_sr(vdi):
        with lv_activated(host, path):
            yield path
    else:
        yield path

def qemu_img_info(host: Host, path: str) -> dict[str, Any]:
    return json.loads(host.ssh(f'qemu-img info --output=json {path} 2>/dev/null'))

def qemu_img_check(host: Host, path: str) -> dict[str, Any]:
    """
    Run `qemu-img check` and return its JSON result.

    The command exits with a non-zero status when leaks or corruptions are found:
    the caller is in charge of looking at the result.
    """
    res = host.ssh(f'qemu-img check --output=json {path} 2>/dev/null', check=False, simple_output=False)
    assert res.stdout, f'qemu-img check {path} gave no output (status {res.returncode})'
    return json.loads(res.stdout)

def assert_image_is_sane(host: Host, path: str) -> dict[str, Any]:
    check = qemu_img_check(host, path)
    logging.info(f'qemu-img check of {path}: {check}')
    assert check.get('check-errors', 0) == 0, f'qemu-img check failed on {path}: {check}'
    assert check.get('corruptions', 0) == 0, f'corruptions found in {path}: {check}'
    assert check.get('leaks', 0) == 0, f'leaked clusters found in {path}: {check}'
    return check

def convert_options(cluster_size: int, extended_l2: bool) -> str:
    return f'-o cluster_size={cluster_size},extended_l2={"on" if extended_l2 else "off"}'

def compress_vdi_image(host: Host, vdi: VDI, *, extended_l2: bool | None = None) -> dict[str, Any]:
    """
    Rewrite the image of a detached VDI with compressed clusters.

    Only the clusters which actually compress are stored compressed by qemu-img, the
    others (random data) are stored as is: the result mixes both kinds of clusters.
    The cluster size is kept, the extended L2 feature too unless `extended_l2` is given.

    Returns the `qemu-img check` result of the new image.
    """
    with opened_image(host, vdi) as path:
        info = qemu_img_info(host, path)
        assert info['format'] == 'qcow2', f'{vdi} is not a QCOW2 image: {info}'
        assert 'backing-filename' not in info, f'{vdi} has a parent, only a standalone image can be compressed'
        cluster_size = info['cluster-size']
        use_extended_l2: bool = info['format-specific']['data'].get('extended-l2', False) \
            if extended_l2 is None else extended_l2
        opts = convert_options(cluster_size, use_extended_l2)
        logging.info(f'Compress the image of {vdi} ({path}, cluster size {cluster_size}, '
                     f'extended L2 {use_extended_l2})')

        if is_lvm_sr(vdi):
            # Compress into a temporary LV of the same size, then copy the result back:
            # the LV of the VDI must keep its name and tags.
            lv_size = int(host.ssh(f'blockdev --getsize64 {path}'))
            tmp_lv = f'qcow2-compress-tmp-{randid()}'
            tmp_path = f'/dev/{vg_name(vdi)}/{tmp_lv}'
            host.ssh(f'lvcreate -y -n {tmp_lv} -L {lv_size}B {vg_name(vdi)}')
            try:
                host.ssh(f'qemu-img convert -c -f qcow2 -O qcow2 {opts} {path} {tmp_path}')
                end = qemu_img_check(host, tmp_path)['image-end-offset']
                host.ssh(f'dd if={tmp_path} of={path} bs=1M count={(end + MiB - 1) // MiB} conv=fsync 2>/dev/null')
            finally:
                host.ssh(f'lvremove -f {tmp_path}')
        else:
            tmp_path = f'{path}.compress-tmp-{randid()}'
            try:
                host.ssh(f'qemu-img convert -c -f qcow2 -O qcow2 {opts} {path} {tmp_path}')
                host.ssh(f'mv -f {tmp_path} {path}')
            finally:
                host.ssh(f'rm -f {tmp_path}')

        check = assert_image_is_sane(host, path)
        assert check.get('compressed-clusters', 0) > 0, f'no compressed cluster in {path}: {check}'

    # make SM refresh what it knows about the image (physical utilisation...)
    vdi.sr.scan()
    return check

def create_compressed_image(host: Host, dest: str, virtual_size: int, data_size: int, seed: int, *,
                            extended_l2: bool = False, cluster_size: int = 64 * 1024,
                            internal_snapshot: bool = False) -> dict[str, Any]:
    """
    Create, at `dest` (a file or an existing block device), a compressed QCOW2 image whose
    first `data_size` bytes hold the compressible pattern of `seed`, the rest being unallocated.

    Returns the `qemu-img check` result of the new image.
    """
    raw = host.ssh('mktemp /var/tmp/qcow2-compression-XXXXXX.raw')
    try:
        host.ssh(f'truncate -s {virtual_size} {raw}')
        host.ssh(pattern_generate_cmd(seed, data_size, raw))
        host.ssh(f'qemu-img convert -c -f raw -O qcow2 {convert_options(cluster_size, extended_l2)} {raw} {dest}')
    finally:
        host.ssh(f'rm -f {raw}')
    if internal_snapshot:
        host.ssh(f'qemu-img snapshot -c xcp-ng-tests {dest}')
    check = assert_image_is_sane(host, dest)
    assert check.get('compressed-clusters', 0) > 0, f'no compressed cluster in {dest}: {check}'
    return check

def assert_written_uncompressed(path: str, before: dict[str, Any], after: dict[str, Any]) -> None:
    """
    Check how an image evolved after whole compressed clusters were overwritten.

    Compressed clusters are only produced by `qemu-img convert -c` (or create): new data is
    never compressed, it is appended to the image in standard clusters. So the overwritten
    compressed clusters are gone, and the image grew.
    """
    logging.info(f"{path}: {before.get('compressed-clusters')} -> {after.get('compressed-clusters')} "
                 f"compressed clusters, end offset {before['image-end-offset']} -> {after['image-end-offset']}")
    assert after.get('compressed-clusters', 0) < before['compressed-clusters'], \
        f'overwritten compressed clusters are still compressed in {path}: {before} -> {after}'
    assert after['image-end-offset'] > before['image-end-offset'], \
        f'new data was not appended to {path}: {before} -> {after}'
