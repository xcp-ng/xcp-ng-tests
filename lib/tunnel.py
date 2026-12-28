from __future__ import annotations

import logging

from lib.common import _param_add, _param_clear, _param_get, _param_remove, _param_set
from lib.pif import PIF

from typing import TYPE_CHECKING, Literal, overload

if TYPE_CHECKING:
    from lib.host import Host

class Tunnel:
    xe_prefix = "tunnel"

    def __init__(self, host: Host, uuid: str):
        self.host = host
        self.uuid = uuid

    @overload
    def param_get(self, param_name: str, key: str | None = ..., accept_unknown_key: Literal[False] = ...) -> str:
        ...

    @overload
    def param_get(
        self, param_name: str, key: str | None = ..., accept_unknown_key: Literal[True] = ...
    ) -> str | None:
        ...

    def param_get(self, param_name: str, key: str | None = None, accept_unknown_key: bool = False) -> str | None:
        return _param_get(self.host, self.xe_prefix, self.uuid, param_name, key, accept_unknown_key)

    def param_set(self, param_name: str, value: str | bool | dict[str, str], key: str | None = None) -> None:
        _param_set(self.host, self.xe_prefix, self.uuid, param_name, value, key)

    def param_remove(self, param_name: str, key: str, accept_unknown_key: bool = False) -> None:
        _param_remove(self.host, self.xe_prefix, self.uuid, param_name, key, accept_unknown_key)

    def param_add(self, param_name: str, value: str, key: str | None = None) -> None:
        _param_add(self.host, self.xe_prefix, self.uuid, param_name, value, key)

    def param_clear(self, param_name: str) -> None:
        _param_clear(self.host, self.xe_prefix, self.uuid, param_name)

    def destroy(self) -> None:
        logging.info(f"Destroying Tunnel: {self.uuid}")
        self.host.xe('tunnel-destroy', {'uuid': self.uuid})

    def access_pif(self) -> PIF:
        uuid = self.param_get("access-PIF")
        assert uuid
        return PIF(uuid, self.host)

    def has_bridge(self) -> bool:
        """The access PIF is plugged: the private network's bridge exists in OVS on this host."""
        return self.access_pif().is_currently_attached()

    def transport_pif(self) -> PIF:
        uuid = self.param_get("transport-PIF")
        assert uuid
        return PIF(uuid, self.host)

    def transport_ip(self) -> str | None:
        transport_ip = self.transport_pif().ip()
        assert transport_ip != "", f"the transport PIF of {self.host} has no IP"
        return transport_ip
