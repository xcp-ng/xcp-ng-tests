"""
Definition - Star topology
A star topology is a network of host OVS bridge where each host is connected to a center.
In XAPI, a host OVS bridge is represented by a Tunnel, thus, a star topology is a network of Tunnel.

Definition - Member:
A host is a member of a topology if it has a connected bridge.

Definition - Hub:
A hub is the star member with the highest degree
In converged star, this is the center.

Definition - Center:
A host is a center of a star topology if is connected to all the other members.

Definition - Leg:
A leg of a star topology represents the connection from the center to another member.

Definition - Converged star:
A star is converged when
- the center, has a leg to each of the hosts,
- Each host has exactly one leg to the center.

Definition - Unconverged star:
A star is unconverged when:
- which legs do not all point to the same node (i.e. the center),
- it misses some legs to some hosts

Definition - Full reconcile:
A full reconcile is the operation which rebuilds the full star topology.
It happens after a plugin reset.
After a full reconcile privateNetworks which were configured with a preferred center
will recreate the existing networks put the preferred host as the new center.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from lib.common import safe_split, to_xapi_bool
from lib.network import Network
from lib.pif import PIF
from lib.tunnel import Tunnel
from lib.xo import xo_cli

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from lib.host import Host

PRIVATE_NETWORK_UUID_KEY = 'xo:sdn-controller:private-network-uuid'
VNI_KEY = 'xo:sdn-controller:vni'
ENCAPSULATION_KEY = 'xo:sdn-controller:encapsulation'
ENCRYPTION_KEY = 'xo:sdn-controller:encrypted'

def parse_ovs_tunnel_remote_ips(ovs_vsctl_json: str, vni: str) -> list[str]:
    """
    Return the remote IPs of the tunnel interfaces using the given VNI (OVS option `key`).

    `ovs_vsctl_json` is the output of `ovs-vsctl --format=json --columns=name,options find Interface type=...`,
    e.g. `{"data": [["xapi3_iface1", ["map", [["key", "67"], ["remote_ip", "10.0.0.2"]]]]], ...}`.
    """
    remote_ips = []
    for _name, options in json.loads(ovs_vsctl_json)['data']:
        assert options[0] == 'map', f"unexpected OVS options format: {options}"
        values = dict(options[1])
        if values.get('key') == vni and 'remote_ip' in values:
            remote_ips.append(values['remote_ip'])
    return sorted(remote_ips)

@dataclass
class HostLegs:
    """
    The tunnel legs of a private network found in OVS.
    - The center of the star can have multiple legs
    - Non-center hosts have a single leg
    """
    tunnel: Tunnel
    has_bridge: bool
    remote_ips: list[str]


class OVSStarTopology:
    """The star topology of a private network as found in OVS."""

    def __init__(self, vni: str, hosts: list[HostLegs]):
        # In XO, private networks are represented by UUID
        # In OVS, private networks are identified by VNI_KEY
        self.vni = vni
        self.hosts = hosts

    def legs(self) -> list[HostLegs]:
        return [h for h in self.hosts if h.has_bridge]

    def center(self) -> Tunnel | None:
        """The host with a bridge that all the other hosts with a bridge have a leg to, if any."""
        legs = self.legs()
        if len(legs) == 1:
            return legs[0].tunnel
        for candidate in legs:
            ip = candidate.tunnel.transport_ip()
            if all(ip in other.remote_ips for other in legs if other is not candidate):
                return candidate.tunnel
        return None

    def _hub(self) -> HostLegs:
        legs = self.legs()
        return max(legs, key=lambda candidate: (
            sum(candidate.tunnel.transport_ip() in other.remote_ips for other in legs if other is not candidate),
            len(candidate.remote_ips),
        ))

    def problems(self) -> list[str]:
        """Return why the star isn't converged, or an empty list if it is."""
        legs = self.legs()
        if not legs:
            return ["no host has the private network's bridge"]

        # compare with the most likely center, to report each wrong or missing leg
        hub = self._hub()
        hub_name = hub.tunnel.host.name()
        problems = []
        if self.center() is None:
            problems.append(f"no center: not all the hosts with a bridge have a leg to {hub_name}, the most likely one")
        for leaf in legs:
            if leaf is hub:
                continue
            name = leaf.tunnel.host.name()
            if leaf.tunnel.transport_ip() not in hub.remote_ips:
                problems.append(f"{hub_name} has no leg to {name}")
            if leaf.remote_ips != [hub.tunnel.transport_ip()]:
                problems.append(
                    f"{name} has legs to {leaf.remote_ips} instead of only {hub_name} ({hub.tunnel.transport_ip()})"
                )
        return problems

    def stale_legs(self) -> list[str]:
        """Legs to hosts without a bridge or to unknown IPs: frames sent there are dropped."""
        names = {leg.tunnel.transport_ip(): leg.tunnel.host.name() for leg in self.legs()}
        return [
            f"{h.tunnel.host.name()} -> {ip}"
            for h in self.hosts
            for ip in h.remote_ips
            if ip not in names
        ]

    def __str__(self) -> str:
        center = self.center()
        lines = [f"VNI {self.vni}, center: {center.host.name() if center else 'none'}"]
        names = {h.tunnel.transport_ip(): h.tunnel.host.name() for h in self.hosts}
        for h in self.hosts:
            legs = ', '.join(f"{names.get(ip, '?')} ({ip})" for ip in h.remote_ips) or 'none'
            bridge = 'bridge' if h.has_bridge else 'NO BRIDGE'
            lines.append(f"  {h.tunnel.host.name()} ({h.tunnel.transport_ip()}, {bridge}): legs to {legs}")
        return '\n'.join(lines)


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

    @staticmethod
    def _pool_host(network: Network, host_uuid: str) -> Host:
        """Return the host of the network's pool with this UUID."""
        for host in network.host.pool.hosts:
            if host.uuid == host_uuid:
                return host
        raise Exception(f"Host {host_uuid} not found in the pool of network {network.uuid}")

    def tunnels(self) -> list[Tunnel]:
        """Return the tunnels of all the hosts of all the pools."""
        tunnels = []
        for network in self.networks:
            for pif_uuid in network.pif_uuids():
                access_pif = PIF(pif_uuid, network.host)
                host = self._pool_host(network, access_pif.param_get('host-uuid'))
                for tunnel_uuid in safe_split(access_pif.param_get('tunnel-access-PIF-of'), '; '):
                    tunnels.append(Tunnel(host, tunnel_uuid))
        return tunnels

    def tunnel(self, host: Host) -> Tunnel | None:
        """Return the tunnel of the host: the one whose access PIF is on this host."""
        for network in self.networks:
            if network.host.pool.uuid != host.pool.uuid:
                continue
            pif_uuids = safe_split(network.host.xe('pif-list', {
                'network-uuid': network.uuid,
                'host-uuid': host.uuid,
            }, minimal=True))
            for pif_uuid in pif_uuids:
                for tunnel_uuid in safe_split(PIF(pif_uuid, host).param_get('tunnel-access-PIF-of'), '; '):
                    return Tunnel(host, tunnel_uuid)
        return None

    def vni(self) -> str:
        """Private Network identifier i.e. VXLAN VNI or GRE key"""
        return self.networks[0].param_get('other-config', key=VNI_KEY)

    def encapsulation(self) -> str:
        return self.networks[0].param_get('other-config', key=ENCAPSULATION_KEY)

    def encrypted(self) -> bool:
        # Parameter may be None, 'true' or 'false'
        enc_key = self.networks[0].param_get('other-config', key=ENCRYPTION_KEY, accept_unknown_key=True)
        if not enc_key:
            return False
        return enc_key == "true"

    def ovs_star_topology(self, tunnels: list[Tunnel] | None = None) -> OVSStarTopology:
        if tunnels is None:
            tunnels = self.tunnels()
        vni = self.vni()
        encapsulation = self.encapsulation()
        legs = []
        for tunnel in tunnels:
            output = tunnel.host.ssh(
                f"ovs-vsctl --format=json --columns=name,options find Interface type={encapsulation}"
            )
            legs.append(HostLegs(tunnel, tunnel.has_bridge(), parse_ovs_tunnel_remote_ips(output, vni)))
        return OVSStarTopology(vni, legs)

    def destroy(self) -> None:
        logging.info(f"Destroying private network: {self.uuid}")
        for tunnel in self.tunnels():
            tunnel.destroy()
        for network in self.networks:
            network.destroy()
