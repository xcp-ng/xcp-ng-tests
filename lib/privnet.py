from __future__ import annotations

import json
import logging

from lib.common import safe_split, to_xapi_bool
from lib.network import Network
from lib.pif import PIF
from lib.tunnel import Tunnel
from lib.xo import xo_cli

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from lib.host import Host

PRIVATE_NETWORK_UUID_KEY = 'xo:sdn-controller:private-network-uuid'

class PrivateNetwork:
    """
    A private network managed by the XO sdn-controller plugin.
    It creates:
    - a XAPI network for each pool
    - a dedicated tunnel for each host
    """

    def __init__(self, networks: list[Network]):
        assert networks, "a private network must have at least one network"
        self.networks = networks
        self.uuid = networks[0].param_get('other-config', key=PRIVATE_NETWORK_UUID_KEY)

    @classmethod
    def create(
        cls,
        name: str,
        pifs: list[PIF],
        *,
        description: str = '',
        encapsulation: Literal['gre', 'vxlan'] = 'gre',
        encrypted: bool = False,
        mtu: int | None = None,
        preferred_center: Host | None = None,
    ) -> PrivateNetwork:
        """Create a private network spanning the pools of the given PIFs."""
        pools = [pif.host.pool for pif in pifs]
        pool_uuids = [pool.uuid for pool in pools]
        assert pifs, "at least one PIF is required"
        assert len(set(pool_uuids)) == len(pool_uuids), "exactly one PIF per pool is required"

        args = {
            'poolIds': f'json:{json.dumps(pool_uuids)}',
            'pifIds': f'json:{json.dumps([pif.uuid for pif in pifs])}',
            'name': name,
            'description': description,
            'encapsulation': encapsulation,
            'encrypted': to_xapi_bool(encrypted),
        }
        if mtu is not None:
            args['mtu'] = f'json:{mtu}'
        if preferred_center is not None:
            args['preferredCenterId'] = preferred_center.uuid

        # Older versions of the plugin don't return the created networks, so look for them in each pool.
        masters = [pool.master for pool in pools]
        existing = [cls._network_uuids(master, name) for master in masters]

        logging.info(f"Creating private network '{name}' on pools {pool_uuids}")
        xo_cli('sdnController.createPrivateNetwork', args)

        networks = []
        for master, existing_uuids in zip(masters, existing):
            created = cls._network_uuids(master, name) - existing_uuids
            assert len(created) == 1, f"expected one new network '{name}' on {master}, got {created}"
            networks.append(Network(master, created.pop()))

        private_network = cls(networks)
        logging.info(f"New private network: {private_network.uuid} (networks: {[n.uuid for n in networks]})")
        return private_network

    @staticmethod
    def _network_uuids(host: Host, name: str) -> set[str]:
        return set(safe_split(host.xe('network-list', {'name-label': name}, minimal=True)))

    def tunnels(self) -> list[Tunnel]:
        """Return the tunnels of all the hosts of all the pools."""
        return [
            Tunnel(network.host, tunnel_uuid)
            for network in self.networks
            for pif_uuid in network.pif_uuids()
            for tunnel_uuid in safe_split(PIF(pif_uuid, network.host).param_get('tunnel-access-PIF-of'), '; ')
        ]

    def tunnel(self, host: Host) -> Tunnel | None:
        """Return the tunnel of the host."""
        for network in self.networks:
            if network.host.uuid != host.uuid:
                continue
            for pif_uuid in network.pif_uuids():
                access_pif = PIF(pif_uuid, network.host)
                for tunnel_uuid in safe_split(access_pif.param_get('tunnel-access-PIF-of'), '; '):
                    return Tunnel(network.host, tunnel_uuid)
        return None

    def destroy(self) -> None:
        """Destroy the tunnels and networks. No VIF must be plugged on them."""
        logging.info(f"Destroying private network: {self.uuid}")
        for tunnel in self.tunnels():
            tunnel.destroy()
        for network in self.networks:
            network.destroy()
