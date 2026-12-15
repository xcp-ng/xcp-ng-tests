from __future__ import annotations

import base64
import json
import logging
import os

from lib.common import (
    MiB,
    XeParams,
    _param_add,
    _param_clear,
    _param_get,
    _param_remove,
    _param_set,
    ensure_type,
    strtobool,
    wait_for,
)

from typing import TYPE_CHECKING, Callable, Literal, TypeAlias, TypeVar, overload

if TYPE_CHECKING:
    from lib.host import Host
    from lib.sr import SR

R = TypeVar("R")

ImageFormat: TypeAlias = Literal['qcow2', 'raw', 'vhd']

class VDI:
    xe_prefix = "vdi"
    sr: SR

    @overload
    def __init__(self, uuid: str, *, host: Host, sr: Literal[None] = ...) -> None:
        ...

    @overload
    def __init__(self, uuid: str, *, host: Literal[None] = ..., sr: SR) -> None:
        ...

    def __init__(self, uuid: str, *, host: Host | None = None, sr: SR | None = None) -> None:
        self.uuid = uuid
        # TODO: use a different approach when migration is possible
        if sr is None:
            assert host
            sr = host.get_sr_from_vdi_uuid(self.uuid)
            assert sr is not None
            self.sr = sr
        else:
            self.sr = sr

    def name(self) -> str:
        return self.param_get('name-label')

    def destroy(self) -> None:
        logging.info("Destroy %s", self)
        self.sr.pool.master.xe('vdi-destroy', {'uuid': self.uuid})

    def clone(self) -> VDI:
        uuid = self.sr.pool.master.xe('vdi-clone', {'uuid': self.uuid})
        return VDI(uuid, sr=self.sr)

    def snapshot(self) -> VDI:
        uuid = self.sr.pool.master.xe('vdi-snapshot', {'uuid': self.uuid})
        return VDI(uuid, sr=self.sr)

    def readonly(self) -> bool:
        return strtobool(self.param_get("read-only"))

    def get_virtual_size(self) -> int:
        return int(self.param_get("virtual-size"))

    def resize(self, new_size: int, online: bool = False) -> None:
        logging.info(f"Resizing VDI {self.uuid} to {new_size}" + (" (online)" if online else ""))
        args: XeParams = {"uuid": self.uuid, "disk-size": str(new_size)}
        if online:
            args["online"] = True
        self.sr.pool.master.xe("vdi-resize", args)

    def enable_cbt(self) -> None:
        logging.info(f"Enable CBT on VDI {self.uuid}")
        self.sr.pool.master.xe("vdi-enable-cbt", {"uuid": self.uuid})

    def list_changed_blocks(self, vdi_to: VDI) -> set[int]:
        bitmap = base64.b64decode(self.sr.pool.master.xe('vdi-list-changed-blocks', {
            'vdi-from-uuid': self.uuid,
            'vdi-to-uuid': vdi_to.uuid,
        }))
        return {i for i in range(len(bitmap) * 8) if bitmap[i // 8] & (0x80 >> (i % 8))}

    def is_paused(self) -> bool:
        """Whether SM paused the tapdisk of the VDI, e.g. for a resize or a coalesce."""
        return self.param_get('sm-config', key='paused', accept_unknown_key=True) is not None

    def image_path(self, image_format: ImageFormat) -> str:
        if self.sr.is_lvm():
            prefix = {'vhd': 'VHD', 'qcow2': 'QCOW2'}[image_format]
            return f'/dev/VG_XenStorage-{self.sr.uuid}/{prefix}-{self.uuid}'
        return f'/run/sr-mount/{self.sr.uuid}/{self.uuid}.{image_format}'

    def check_image(self, image_format: ImageFormat, attached: bool = False) -> None:
        """`attached`: an idle tapdisk has the VDI open. LVM: local SRs only, LVs are activated behind SM's back."""
        host = self.sr.main_host()
        chain: list[VDI] = [self]
        parent = self.get_parent()
        while parent is not None:
            chain.append(VDI(parent, sr=self.sr))
            parent = chain[-1].get_parent()
        paths = [v.image_path(image_format) for v in chain]
        activated = []
        try:
            if self.sr.is_lvm():
                for path in paths:
                    if not host.lv_active(path):
                        host.ssh(f'lvchange -ay {path}')
                        activated.append(path)
            if image_format == 'vhd':
                # -p: check the parents too; -i: tapdisk invalidates the primary footer of the images it opens
                host.ssh(f'vhd-util check -p -n {paths[0]}' + (' -i' if attached else ''))
                image_sizes = [int(host.ssh(f'vhd-util query -v -n {path}')) * MiB for path in paths]
            else:
                # -U: don't lock the images, which tapdisk may have open
                for path in paths:
                    host.ssh(f'qemu-img check -U {path}')
                images = json.loads(host.ssh(f'qemu-img info -U --backing-chain --output=json {paths[0]}'))
                assert [os.path.basename(i['filename']) for i in images] == [os.path.basename(p) for p in paths]
                image_sizes = [int(i['virtual-size']) for i in images]
            sizes = [v.get_virtual_size() for v in chain]
            assert image_sizes == sizes
            # after a resize, a child may be bigger than its parent, never smaller
            assert sizes == sorted(sizes, reverse=True)
        finally:
            for path in activated:
                host.ssh(f'lvchange -an {path}')

    def __str__(self) -> str:
        return f"VDI {self.uuid} on SR {self.sr.uuid}"

    def get_parent(self) -> str | None:
        return self.param_get("sm-config", key="vhd-parent", accept_unknown_key=True)

    def get_image_format(self) -> ImageFormat | None:
        v = self.param_get("sm-config", key="image-format", accept_unknown_key=True)
        if v is None:
            return None
        return ensure_type(ImageFormat, v)

    @overload
    def param_get(self, param_name: str, key: str | None = ...,
                  accept_unknown_key: Literal[False] = ...) -> str:
        ...

    @overload
    def param_get(self, param_name: str, key: str | None = ...,
                  accept_unknown_key: Literal[True] = ...) -> str | None:
        ...

    def param_get(self, param_name: str, key: str | None = None,
                  accept_unknown_key: bool = False) -> str | None:
        return _param_get(self.sr.pool.master, self.xe_prefix, self.uuid,
                          param_name, key, accept_unknown_key)

    def param_set(self, param_name: str, value: str, key: str | None = None) -> None:
        _param_set(self.sr.pool.master, self.xe_prefix, self.uuid,
                   param_name, value, key)

    def param_add(self, param_name: str, value: str, key: str | None = None) -> None:
        _param_add(self.sr.pool.master, self.xe_prefix, self.uuid,
                   param_name, value, key)

    def param_clear(self, param_name: str) -> None:
        _param_clear(self.sr.pool.master, self.xe_prefix, self.uuid,
                     param_name)

    def param_remove(self, param_name: str, key: str, accept_unknown_key: bool = False) -> None:
        _param_remove(self.sr.pool.master, self.xe_prefix, self.uuid,
                      param_name, key, accept_unknown_key)

    def wait_for_coalesce(self, fn: Callable[[], R] | None = None) -> R | None:
        previous_parent = self.get_parent()
        ret = None
        if fn is not None:
            ret = fn()
        # It is necessary to wait a long time because the GC can be paused for more than 5 minutes.
        # And it is also necessary to allow a sufficiently long merge time which depends on the amount of data.
        wait_for(lambda: self.get_parent() != previous_parent, msg="Waiting for coalesce", timeout_secs=10 * 60)
        logging.info("Coalesce done")
        return ret
