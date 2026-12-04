from __future__ import annotations

import logging

from lib.common import XeParams, _param_add, _param_clear, _param_get, _param_remove, _param_set
from lib.sr import SR

from typing import TYPE_CHECKING, Literal, overload

if TYPE_CHECKING:
    from lib.host import Host

class BaseVM:
    """ Base class for VM and Snapshot. """

    xe_prefix = "vm"
    uuid: str

    def __init__(self, uuid: str, host: Host):
        logging.info("New %s: %s", type(self).__name__, uuid)
        self.uuid = uuid
        self.host = host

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
        return _param_get(self.host, self.xe_prefix, self.uuid,
                          param_name, key, accept_unknown_key)

    def param_set(self, param_name: str, value: str | bool | dict[str, str], key: str | None = None) -> None:
        _param_set(self.host, self.xe_prefix, self.uuid,
                   param_name, value, key)

    def param_remove(self, param_name: str, key: str, accept_unknown_key: bool = False) -> None:
        _param_remove(self.host, self.xe_prefix, self.uuid,
                      param_name, key, accept_unknown_key)

    def param_add(self, param_name: str, value: str, key: str | None = None) -> None:
        _param_add(self.host, self.xe_prefix, self.uuid,
                   param_name, value, key)

    def param_clear(self, param_name: str) -> None:
        _param_clear(self.host, self.xe_prefix, self.uuid,
                     param_name)

    def name(self) -> str:
        n = self.param_get('name-label')
        assert isinstance(n, str)
        return n

    def description(self) -> str:
        description = self.param_get('name-description')
        assert isinstance(description, str)
        return description

    # @abstractmethod
    def _disk_list(self) -> str:
        raise NotImplementedError()

    def vdi_uuids(self, sr_uuid: str | None = None) -> list[str]:
        output = self._disk_list()
        if output == '':
            return []

        vdis = output.split(',')

        if sr_uuid is None:
            return vdis

        vdis_on_sr = []
        for vdi in vdis:
            if self.host.pool.get_vdi_sr_uuid(vdi) == sr_uuid:
                vdis_on_sr.append(vdi)
        return vdis_on_sr

    def all_vdis_on_host(self, host: Host) -> bool:
        for vdi_uuid in self.vdi_uuids():
            sr = SR(self.host.pool.get_vdi_sr_uuid(vdi_uuid), self.host.pool)
            if not sr.attached_to_host(host):
                return False
        return True

    def all_vdis_on_sr(self, sr: SR) -> bool:
        return all(self.host.pool.get_vdi_sr_uuid(vdi_uuid) == sr.uuid for vdi_uuid in self.vdi_uuids())

    def get_sr(self) -> SR:
        # in this method we assume the SR of the first VDI is the VM SR
        vdis = self.vdi_uuids()
        assert len(vdis) > 0, "Don't ask for the SR of a VM without VDIs!"
        sr = SR(self.host.pool.get_vdi_sr_uuid(vdis[0]), self.host.pool)
        assert sr.attached_to_host(self.host)
        return sr

    def export(self, filepath: str, compress: str = 'none', use_cache: bool = False,
               host: Host | None = None) -> None:
        """Export the VM to `filepath`, written on `host` (default: self.host)."""
        host = host or self.host
        logging.info("Export VM %s to %s on %s with compress=%s", self.uuid, filepath, host.hostname_or_ip, compress)
        params: XeParams = {
            'uuid': self.uuid,
            'compress': compress,
            'filename': filepath
        }
        host.xe('vm-export', params)
