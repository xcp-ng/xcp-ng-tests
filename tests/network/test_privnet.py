"""
Enumeration of events for private networks:
- [x] No particular event
- [x] Restart Plugin => XAPI tunnels and networks keep living so everything should keep working
- [x] Non-center Host Restarted
- [x] Center Host Restart
- [x] Unplug/plug star center access PIF => Triggers a PifUpdated event which triggers Reelection
- [x] Unplug/plug star non-center access PIF
- [x] Host joins pool
- [ ] Center host withdrawn from pool => A new center is elected, all legs are updated to point to it
- [x] Non-center host withdrawn from pool => On the center, check that the leg to the removed host was cleaned up
- [ ] Non-center host is disabled (maintenance)
- [ ] Center host is disabled (maintenance)
- [ ] Non-center restarts xapi toolstack => VM keep running but live=False && enabled=False

- [N] Non-center Host start/stop answering heartbeats => Complex to test because host are seen dead
        by XAPI after a timeout of 10 minutes !

[x]: Implemented
[N]: should Not be implemented
[ ]: TODO
"""
from __future__ import annotations

import pytest

import logging
import time
from concurrent.futures import ThreadPoolExecutor

from lib.commands import SSHCommandFailed
from lib.common import InterruptShield, is_uuid, safe_split, strtobool, wait_for
from lib.host import Host
from lib.network import Network
from lib.privnet import OVSStarTopology, PrivateNetwork
from lib.tunnel import Tunnel
from lib.vif import VIF
from lib.vm import VM
from lib.xo import xo_plugin_load, xo_plugin_unload

from .conftest import migrate_running_vms

# time for the SDN controller to rebuild a star after a change, measured in seconds
STAR_CONVERGENCE_TIMEOUT = 120

TCPDUMP_FILTERS = {
    ("gre", False): "proto 47",
    ("vxlan", False): "udp port 4789",
    ("gre", True): "esp",
    ("vxlan", True): "esp",
}

def find_host(tunnels: list[Tunnel], host: Host) -> Tunnel:
    return next(tunnel for tunnel in tunnels if tunnel.host.uuid == host.uuid)

def stop_vms(vm1: VM, vm2: VM) -> None:
    for vm in (vm1, vm2):
        vm.destroy(verify=True)

def start_vms(hostA1: Host, hostB1: Host,
              vm1: VM, vm2: VM,
              vif1: VIF, vif2: VIF) -> None:
    vm1.start(on=hostA1.name())
    vm2.start(on=hostB1.name())
    vm1.wait_for_vm_running_and_ssh_up()
    vm2.wait_for_vm_running_and_ssh_up()
    for vm, vif, ip in ((vm1, vif1, '10.0.0.1'), (vm2, vif2, '10.0.0.2')):
        device = f"eth{vif.param_get('device')}"
        vm.ssh(f"ip addr add {ip}/24 dev {device} && ip link set {device} up")


def check_traffic(hostA1: Host, hostB1: Host,
                  vm1: VM, vm2: VM,
                  privnet: PrivateNetwork,
                  step: str = "test") -> None:
    """
    Exchange frames between a VM on hostA1 and a VM on hostB1, through the private network
    and check that the encapsulation and encryption fits the desired configuration.
    """
    tunnels = privnet.tunnels()
    if not (find_host(tunnels, hostA1).has_bridge() and find_host(tunnels, hostB1).has_bridge()):
        logging.warning(f"[{step}] hostA1 or hostB1 has no bridge: traffic not checked")
        return
    logging.info(f"[{step}] Checking traffic between {vm1.name()} on {hostA1} and {vm2.name()} on {hostB1}")

    tunnel = privnet.tunnel(hostA1)
    assert tunnel
    transPif = tunnel.transport_pif()
    transDevice = transPif.device()
    logging.info(f"Capture packets on {transDevice}")
    tunnel_protocol = privnet.encapsulation()
    tunnel_encryption = privnet.encrypted()
    tcpdump_filter = TCPDUMP_FILTERS[(tunnel_protocol, tunnel_encryption)]
    # Capture a single packet (exit code 0) or timeout (exit code 124)
    with ThreadPoolExecutor(max_workers=1) as executor:
        # Starts tcpdump in the background: exit 0 = packet captured,
        # 124 = timeout, so SSHCommandFailed is raised in the thread
        capture = executor.submit(
            hostA1.ssh,
            f"timeout 20s tcpdump -ni {transDevice} '{tcpdump_filter}' -c 1",
        )

        logging.info("Ping VMs")
        vm1.ssh("ping -c3 -w10 10.0.0.2")
        vm2.ssh("ping -c3 -w10 10.0.0.1")
        capture.result()


def reload_sdn_controller() -> None:
    logging.info("Reloading the SDN controller plugin")
    xo_plugin_unload('sdn-controller')
    xo_plugin_load('sdn-controller')


def wait_for_star(
    privnet: PrivateNetwork, tunnels: list[Tunnel], step: str, timeout_secs: int = STAR_CONVERGENCE_TIMEOUT
) -> OVSStarTopology:
    """Wait for the private network's legs in OVS to form a complete star, and return it."""
    logging.info(f"[{step}] Waiting for the star of private network {privnet.uuid} to converge")
    deadline = time.monotonic() + timeout_secs
    while True:
        topology = privnet.ovs_star_topology(tunnels)
        problems = topology.problems()
        if not problems:
            logging.info(f"[{step}] Star converged:\n{topology}")
            stale = topology.stale_legs()
            if stale:
                logging.warning(f"[{step}] Legs to hosts without bridge (frames dropped there): {stale}")
            return topology
        if time.monotonic() > deadline:
            pytest.fail(
                f"[{step}] the star didn't converge in {timeout_secs}s:\n{topology}\nproblems:\n  "
                + "\n  ".join(problems)
            )
        time.sleep(5)
        logging.info(topology)


class TestSimple:
    # TODO libreswan < 5.0 contains a non-deterministic bug for IPSEC establishment
    @pytest.mark.parametrize("tunnel_encryption", [False])
    @pytest.mark.small_vm
    def test_intrapool(
        self,
        tunnel_protocol: str,
        tunnel_encryption: bool,
        hostA1: Host,
        hostA2: Host,
        intrapool_privnet: PrivateNetwork,
        imported_vm: VM,
        interrupt_shield: InterruptShield,
    ) -> None:
        """Test intra-pool private network."""
        netA = intrapool_privnet.networks[0]
        with interrupt_shield() as defer:
            vm1 = imported_vm.clone()
            defer(lambda: vm1.destroy())
        with interrupt_shield() as defer:
            vm2 = imported_vm.clone()
            defer(lambda: vm2.destroy())

        vif1 = vm1.create_vif(len(vm1.vifs()), network_uuid=netA.uuid)
        vif2 = vm2.create_vif(len(vm2.vifs()), network_uuid=netA.uuid)

        start_vms(hostA1, hostA2, vm1, vm2, vif1, vif2)

        check_traffic(hostA1, hostA2, vm1, vm2, intrapool_privnet, "test")

    # TODO libreswan < 5.0 contains a non-deterministic bug for IPSEC establishment

    @pytest.mark.parametrize("tunnel_encryption", [False])
    @pytest.mark.small_vm
    def test_xpool(
        self,
        tunnel_protocol: str,
        tunnel_encryption: bool,
        xpool_privnet: PrivateNetwork,
        cloned_vm: VM,
        cloned_vm_on_hostB1: VM,
        interrupt_shield: InterruptShield,
    ) -> None:
        """Test cross-pool private network."""
        vm1, vm2 = cloned_vm, cloned_vm_on_hostB1
        netA, netB = xpool_privnet.networks[0], xpool_privnet.networks[1]
        hostA1, hostB1 = netA.host, netB.host

        vif1 = vm1.create_vif(len(vm1.vifs()), network_uuid=netA.uuid)
        vif2 = vm2.create_vif(len(vm2.vifs()), network_uuid=netB.uuid)

        start_vms(hostA1, hostB1, vm1, vm2, vif1, vif2)

        check_traffic(hostA1, hostB1, vm1, vm2, xpool_privnet, "test")

    # TODO libreswan < 5.0 contains a non-deterministic bug for IPSEC establishment

    @pytest.mark.parametrize("tunnel_encryption", [False])
    @pytest.mark.small_vm
    def test_xpool_restart_plugin(
        self,
        tunnel_protocol: str,
        tunnel_encryption: bool,
        xpool_privnet: PrivateNetwork,
        cloned_vm: VM,
        cloned_vm_on_hostB1: VM,
        interrupt_shield: InterruptShield,
    ) -> None:
        """Test plugin reload"""
        vm1, vm2 = cloned_vm, cloned_vm_on_hostB1
        netA, netB = xpool_privnet.networks[0], xpool_privnet.networks[1]
        hostA1, hostB1 = netA.host, netB.host

        vif1 = vm1.create_vif(len(vm1.vifs()), network_uuid=netA.uuid)
        vif2 = vm2.create_vif(len(vm2.vifs()), network_uuid=netB.uuid)

        start_vms(hostA1, hostB1, vm1, vm2, vif1, vif2)

        check_traffic(hostA1, hostB1, vm1, vm2, xpool_privnet, "pre-plugin-reload")

        reload_sdn_controller()

        check_traffic(hostA1, hostB1, vm1, vm2, xpool_privnet, "post-plugin-reload")


def remove_bridge(unplugged: list[Tunnel], tunnel: Tunnel) -> None:
    """Unplug the tunnel access PIF of a host"""
    logging.info(f"Unplugging the access PIF of {tunnel.host}")
    tunnel.access_pif().host.xe('pif-unplug', {'uuid': tunnel.access_pif().uuid})
    unplugged.append(tunnel)

def restore_bridges(unplugged: list[Tunnel]) -> None:
    """Plug back tunnel PIFs"""
    while unplugged:
        tunnel = unplugged.pop()
        logging.info(f"Plugging the access PIF of {tunnel.host} back")
        tunnel.access_pif().host.xe('pif-plug', {'uuid': tunnel.access_pif().uuid})

class TestStarConvergence:

    # TODO libreswan < 5.0 contains a non-deterministic bug for IPSEC establishment
    @pytest.mark.parametrize("tunnel_encryption", [False])
    @pytest.mark.small_vm
    def test_xpool_center_reelection(
        self,
        tunnel_protocol: str,
        tunnel_encryption: bool,
        hostA1: Host,
        hostA2: Host,
        hostB1: Host,
        xpool_privnet_center_hostA2: PrivateNetwork,
        cloned_vm: VM,
        cloned_vm_on_hostB1: VM,
        interrupt_shield: InterruptShield,
    ) -> None:
        """Test disconnection of center access PIF."""
        privnet = xpool_privnet_center_hostA2
        tunnels = privnet.tunnels()
        netA, netB = privnet.networks
        vm1, vm2 = cloned_vm, cloned_vm_on_hostB1
        unplugged: list[Tunnel] = []

        # 1. Create star with center hostA2
        topology = wait_for_star(privnet, tunnels, "creation")
        center = topology.center()
        assert center is not None and center.host.uuid == hostA2.uuid, \
            f"the preferred center {hostA2} should be the center:\n{topology}"

        vif1 = vm1.create_vif(len(vm1.vifs()), network_uuid=netA.uuid)
        vif2 = vm2.create_vif(len(vm2.vifs()), network_uuid=netB.uuid)

        try:
            start_vms(hostA1, hostB1, vm1, vm2, vif1, vif2)

            check_traffic(hostA1, hostB1, vm1, vm2, privnet, "creation")

            # 2. the preferred center loses its bridge: another center must be elected,
            #    and every leg, including those of the other pool, must be moved to it
            remove_bridge(unplugged, find_host(tunnels, hostA2))
            topology = wait_for_star(privnet, tunnels, "preferred center without bridge")
            first_center = topology.center()
            assert first_center is not None and first_center.host.uuid != hostA2.uuid
            check_traffic(hostA1, hostB1, vm1, vm2, privnet, "preferred center without bridge")
        finally:
            restore_bridges(unplugged)

    # TODO libreswan < 5.0 contains a non-deterministic bug for IPSEC establishment
    @pytest.mark.parametrize("tunnel_encryption", [False])
    @pytest.mark.xfail(reason="Will be fixed by XCPNG-????", strict=True)
    @pytest.mark.small_vm
    def test_xpool_non_center_replugged(
        self,
        tunnel_protocol: str,
        tunnel_encryption: bool,
        hostA1: Host,
        hostA2: Host,
        hostB1: Host,
        xpool_privnet_center_hostA1: PrivateNetwork,
        cloned_vm: VM,
        cloned_vm_on_hostB1: VM,
    ) -> None:
        """
        Unplug then plug the access PIF of hostA2, which isn't the center of the star.

        The center must not change, and the other hosts must keep their traffic. Plugging the PIF gives hostA2 an empty
        bridge: the SDN controller must connect it to the center again.
        """
        privnet = xpool_privnet_center_hostA1
        tunnels = privnet.tunnels()
        tunnelA2 = find_host(tunnels, hostA2)
        netA, netB = privnet.networks
        vm1, vm2 = cloned_vm, cloned_vm_on_hostB1
        unplugged: list[Tunnel] = []

        def check_center(topology: OVSStarTopology) -> None:
            center = topology.center()
            assert center is not None and center.host.uuid == hostA1.uuid, \
                f"the preferred center {hostA1} should be the center:\n{topology}"
            stale_legs = topology.stale_legs()
            assert len(stale_legs) == 0, f"No stale legs should remain in {topology}"

        # 1. Create star with center hostA1
        check_center(wait_for_star(privnet, tunnels, "creation"))

        vif1 = vm1.create_vif(len(vm1.vifs()), network_uuid=netA.uuid)
        vif2 = vm2.create_vif(len(vm2.vifs()), network_uuid=netB.uuid)

        try:
            # No VM on hostA2: a VIF would prevent its PIF from being unplugged
            start_vms(hostA1, hostB1, vm1, vm2, vif1, vif2)
            check_traffic(hostA1, hostB1, vm1, vm2, privnet, "creation")

            # 2. hostA2 loses its bridge: nothing must change for the other hosts
            remove_bridge(unplugged, tunnelA2)
            # xe can't get a single key of this map
            wait_for(lambda: 'active: false' in tunnelA2.param_get('status'),
                     f"Wait for the SDN controller to mark the tunnel of {hostA2} as inactive",
                     timeout_secs=STAR_CONVERGENCE_TIMEOUT)
            check_center(wait_for_star(privnet, tunnels, "non-center without bridge"))
            check_traffic(hostA1, hostB1, vm1, vm2, privnet, "non-center without bridge")
        finally:
            restore_bridges(unplugged)

        # 3. the bridge comes back: hostA2 must join the star again without a reload
        check_center(wait_for_star(privnet, tunnels, "non-center bridge back"))
        check_traffic(hostA1, hostB1, vm1, vm2, privnet, "non-center bridge back")

        # 4. a VM on hostA2 must reach the other pool
        vm1.shutdown(verify=True, force=True)
        vm2.shutdown(verify=True, force=True)
        start_vms(hostA2, hostB1, vm1, vm2, vif1, vif2)
        check_traffic(hostA2, hostB1, vm1, vm2, privnet, "VM on the non-center")

    # TODO libreswan < 5.0 contains a non-deterministic bug for IPSEC establishment
    @pytest.mark.parametrize("tunnel_encryption", [False])
    @pytest.mark.xfail(reason="Will be fixed by XCPNG-4319", strict=True)
    @pytest.mark.small_vm
    def test_xpool_center_moves(
        self,
        tunnel_protocol: str,
        tunnel_encryption: bool,
        hostA1: Host,
        hostA2: Host,
        hostB1: Host,
        xpool_privnet_center_hostA2: PrivateNetwork,
        cloned_vm: VM,
        cloned_vm_on_hostB1: VM,
        interrupt_shield: InterruptShield,
    ) -> None:
        privnet = xpool_privnet_center_hostA2
        tunnels = privnet.tunnels()
        netA, netB = privnet.networks
        vm1, vm2 = cloned_vm, cloned_vm_on_hostB1
        unplugged: list[Tunnel] = []

        vif1 = vm1.create_vif(len(vm1.vifs()), network_uuid=netA.uuid)
        vif2 = vm2.create_vif(len(vm2.vifs()), network_uuid=netB.uuid)

        try:
            # 1. Create star with center hostA2
            topology = wait_for_star(privnet, tunnels, "creation")
            center = topology.center()
            assert center is not None and center.host.uuid == hostA2.uuid, \
                f"the preferred center {hostA2} should be the center:\n{topology}"

            start_vms(hostA1, hostB1, vm1, vm2, vif1, vif2)

            check_traffic(hostA1, hostB1, vm1, vm2, privnet, "creation")

            # 2. the preferred center loses its bridge: another center must be elected,
            #    and every leg, including those of the other pool, must be moved to it
            remove_bridge(unplugged, find_host(tunnels, hostA2))
            topology = wait_for_star(privnet, tunnels, "preferred center without bridge")
            first_center = topology.center()
            assert first_center is not None and first_center.host.uuid != hostA2.uuid
            check_traffic(hostA1, hostB1, vm1, vm2, privnet, "preferred center without bridge")

            # 3. full reconciles (plugin reloads) must keep a complete star
            for i in (1, 2):
                reload_sdn_controller()
                topology = wait_for_star(privnet, tunnels, f"reload {i}")
                first_center = topology.center()
                assert first_center is not None

            # 4. the center loses its bridge: a new center must be elected, and no leg must
            #    still point to the former one
            remove_bridge(unplugged, first_center)
            topology = wait_for_star(privnet, tunnels, "center without bridge")
            second_center = topology.center()
            assert second_center is not None and second_center.host.uuid != first_center.host.uuid
            check_traffic(hostA1, hostB1, vm1, vm2, privnet, "center without bridge")

            # 5. one more reload in this topology
            reload_sdn_controller()
            wait_for_star(privnet, tunnels, "reload with hosts without bridge")

            # 6. the bridges come back: the hosts must join the star again without a reload, and the next
            #    reconcile must elect the preferred center again
            restore_bridges(unplugged)
            wait_for_star(privnet, tunnels, "bridges back")
            reload_sdn_controller()
            topology = wait_for_star(privnet, tunnels, "reload with all bridges")
            center = topology.center()
            assert center is not None and center.host.uuid == hostA2.uuid, \
                f"the preferred center {hostA2} should be the center again:\n{topology}"
            check_traffic(hostA1, hostB1, vm1, vm2, privnet, "reload with all bridges")
        finally:
            restore_bridges(unplugged)


class TestHostJoinsPool:
    """A host which joins a pool after the private network was created must join the private network too."""

    # TODO libreswan < 5.0 contains a non-deterministic bug for IPSEC establishment
    @pytest.mark.parametrize("tunnel_encryption", [False])
    @pytest.mark.xfail(reason="Will be fixed by XCPNG-4320", strict=True)
    @pytest.mark.reboot  # ejecting hostA1 reboots it
    @pytest.mark.small_vm
    def test_xpool_host_joins_pool(
        self,
        tunnel_protocol: str,
        tunnel_encryption: bool,
        hostA1: Host,
        hostB1: Host,
        vm_ref: str,
        xpool_privnet_without_hostA2: PrivateNetwork,
        hostA2_out_of_poolA: Host,
        cloned_vm_on_hostB1: VM,
    ) -> None:
        privnet = xpool_privnet_without_hostA2
        netA, netB = privnet.networks
        pool = hostA1.pool
        if is_uuid(vm_ref):
            pytest.fail("this test can't use a VM UUID: the VM must be importable on the joined host")

        # 1. hostA1 joins pool A, after the private network was created
        logging.info(f"Join {hostA2_out_of_poolA} to pool {hostA1}")
        hostA2_out_of_poolA.join_pool(pool)
        joined_host = pool.get_host_by_uuid(hostA2_out_of_poolA.uuid)

        # 2. the SDN controller must create the tunnel of the private network on the joined host
        def joined_host_access_pifs() -> list[str]:
            return safe_split(hostA1.xe('pif-list', {
                'network-uuid': netA.uuid,
                'host-uuid': joined_host.uuid,
            }, minimal=True))

        wait_for(lambda: len(joined_host_access_pifs()) == 1,
                 f"Wait for the SDN controller to create the tunnel of {joined_host} on private network {privnet.uuid}",
                 timeout_secs=120)

        # 3. a VM on the joined host and a VM on hostB1 must reach each other through the private network
        wait_for(lambda: len(joined_host.local_vm_srs()) > 0, f"Wait for a local SR on {joined_host}")
        local_sr = joined_host.local_vm_srs()[0]
        vm1 = joined_host.import_vm(vm_ref, local_sr.uuid)
        vm2 = cloned_vm_on_hostB1

        vif1 = vm1.create_vif(len(vm1.vifs()), network_uuid=netA.uuid)
        vif2 = vm2.create_vif(len(vm2.vifs()), network_uuid=netB.uuid)

        start_vms(joined_host, hostB1, vm1, vm2, vif1, vif2)

        check_traffic(joined_host, hostB1, vm1, vm2, privnet, "test")


def hosts_with_legs_to(topology: OVSStarTopology, ip: str) -> list[str]:
    """Return the names of the hosts which have a leg to this IP."""
    return [leg.tunnel.host.name() for leg in topology.hosts if ip in leg.remote_ips]


class TestHostEject:

    # TODO libreswan < 5.0 contains a non-deterministic bug for IPSEC establishment
    @pytest.mark.parametrize("tunnel_encryption", [False])
    @pytest.mark.xfail(reason="Will be fixed by XCPNG-4320", strict=True)
    @pytest.mark.reboot  # ejecting hostA2 reboots it
    @pytest.mark.small_vm
    def test_non_center_host_withdrawn(
        self,
        tunnel_protocol: str,
        tunnel_encryption: bool,
        hostA1: Host,
        hostA2_back_in_poolA: Host,
        hostB1: Host,
        xpool_privnet_center_hostA1: PrivateNetwork,
        cloned_vm: VM,
        cloned_vm_on_hostB1: VM,
        interrupt_shield: InterruptShield,
    ) -> None:
        """
        Eject hostA2, which isn't the center of the star, from pool A.

        XAPI destroys the tunnel of hostA2, but not the legs that the SDN controller created toward it on the other
        hosts: the center's leg to hostA2. The SDN controller must remove it, without changing the center, so that
        frames aren't sent anymore to the address of a host which isn't part of the private network.
        """
        hostA2 = hostA2_back_in_poolA
        privnet = xpool_privnet_center_hostA1
        tunnels = privnet.tunnels()
        other_tunnels = [tunnel for tunnel in tunnels if tunnel.host.uuid != hostA2.uuid]
        netA, netB = privnet.networks
        vm1, vm2 = cloned_vm, cloned_vm_on_hostB1

        topology = wait_for_star(privnet, tunnels, "creation")
        center = topology.center()
        assert center is not None and center.host.uuid == hostA1.uuid, \
            f"the preferred center {hostA1} should be the center:\n{topology}"
        removed_ip = find_host(tunnels, hostA2).transport_ip()
        assert removed_ip is not None
        assert hosts_with_legs_to(topology, removed_ip), f"the center should have a leg to {hostA2}:\n{topology}"

        vif1 = vm1.create_vif(len(vm1.vifs()), network_uuid=netA.uuid)
        vif2 = vm2.create_vif(len(vm2.vifs()), network_uuid=netB.uuid)

        start_vms(hostA1, hostB1, vm1, vm2, vif1, vif2)
        check_traffic(hostA1, hostB1, vm1, vm2, privnet, "before the ejection")

        # Eject non-center hostA2
        migrate_running_vms(hostA2, hostA1)
        logging.info(f"Eject {hostA2} from pool {hostA1}")
        hostA1.pool.eject_host(hostA2)

        # The remaining hosts keep their star and their center
        topology = wait_for_star(privnet, other_tunnels, "after the ejection")
        center = topology.center()
        assert center is not None and center.host.uuid == hostA1.uuid, \
            f"the center shouldn't change when a non-center host is withdrawn:\n{topology}"

        # No host keeps a leg to the address of hostA2
        wait_for(lambda: not hosts_with_legs_to(privnet.ovs_star_topology(other_tunnels), removed_ip),
                 f"Wait for the SDN controller to remove the legs to {hostA2} ({removed_ip})",
                 timeout_secs=STAR_CONVERGENCE_TIMEOUT)

        check_traffic(hostA1, hostB1, vm1, vm2, privnet, "after the ejection")

def host_is_live(master: Host, host: Host) -> bool:
    """Whether the master of the pool considers the host as live (it receives its heartbeats)"""
    return strtobool(master.xe('host-param-get', {'uuid': host.uuid, 'param-name': 'host-metrics-live'}))


class TestHostRestart:

    # TODO libreswan < 5.0 contains a non-deterministic bug for IPSEC establishment
    @pytest.mark.parametrize("tunnel_encryption", [False])
    @pytest.mark.xfail(reason="Will be fixed by XCPNG-4319", strict=True)
    @pytest.mark.reboot  # hostA2 is rebooted
    @pytest.mark.small_vm
    def test_non_center_host_restarted(
        self,
        tunnel_protocol: str,
        tunnel_encryption: bool,
        hostA1: Host,
        hostA2: Host,
        hostB1: Host,
        xpool_privnet_center_hostA1: PrivateNetwork,
        cloned_vm: VM,
        cloned_vm_on_hostB1: VM,
        interrupt_shield: InterruptShield,
    ) -> None:
        """
        Restart hostA2, which isn't the center of the star, restarts.

        At boot, XAPI doesn't plug the access PIF of a tunnel: it only brings up physical PIFs, bonds and PIFs with
        an IP. So after the reboot, hostA2 has no bridge for the private network until something plugs the access
        PIF: a VM with a VIF on the network starting there, or the SDN controller. The SDN controller must do it
        and wire hostA2 to the center again, before any VM starts.
        """
        privnet = xpool_privnet_center_hostA1
        tunnels = privnet.tunnels()
        netA, netB = privnet.networks
        vm1, vm2 = cloned_vm, cloned_vm_on_hostB1

        topology = wait_for_star(privnet, tunnels, "creation")
        center = topology.center()
        assert center is not None and center.host.uuid == hostA1.uuid

        vif1 = vm1.create_vif(len(vm1.vifs()), network_uuid=netA.uuid)
        vif2 = vm2.create_vif(len(vm2.vifs()), network_uuid=netB.uuid)
        start_vms(hostA2, hostB1, vm1, vm2, vif1, vif2)
        check_traffic(hostA2, hostB1, vm1, vm2, privnet, "before the reboot")

        # hostA2 restarts, with no VM running on it
        if not vm1.is_halted():
            vm1.shutdown(verify=True, force=True)
        hostA2.reboot()
        wait_for(lambda: not host_is_live(hostA1, hostA2), f"Wait for {hostA1} to mark {hostA2} as not live")

        if tunnel_encryption:
            # the ipsec_services fixture starts these services, but doesn't enable them at boot
            hostA2.ssh("systemctl start ipsec openvswitch-ipsec")

        hostA2.wait_for_host_up()
        hostA2.wait_for_ssh_reachable()
        hostA2.wait_for_xapi_enabled()
        wait_for(lambda: find_host(tunnels, hostA2).has_bridge(),
                 f"Wait for the SDN controller to plug the access PIF of {hostA2} back after its reboot",
                 timeout_secs=STAR_CONVERGENCE_TIMEOUT)

        topology = wait_for_star(privnet, tunnels, "after the reboot")
        center = topology.center()
        assert center is not None and center.host.uuid == hostA1.uuid

        # Start VM1 on hostA2 again and check traffic
        vm1.start(on=hostA2.name())
        vm1.wait_for_vm_running_and_ssh_up()
        device = f"eth{vif1.param_get('device')}"
        vm1.ssh(f"ip addr add 10.0.0.1/24 dev {device} && ip link set {device} up")
        check_traffic(hostA2, hostB1, vm1, vm2, privnet, "after the reboot")

    # TODO libreswan < 5.0 contains a non-deterministic bug for IPSEC establishment
    @pytest.mark.parametrize("tunnel_encryption", [False])
    @pytest.mark.xfail(reason="Will be fixed by XCPNG-4319", strict=True)
    @pytest.mark.reboot  # hostA2 is rebooted
    @pytest.mark.small_vm
    def test_center_host_restarted(
        self,
        tunnel_protocol: str,
        tunnel_encryption: bool,
        hostA1: Host,
        hostA2: Host,
        hostB1: Host,
        xpool_privnet_center_hostA2: PrivateNetwork,
        cloned_vm: VM,
        cloned_vm_on_hostB1: VM,
        interrupt_shield: InterruptShield,
    ) -> None:
        """
        Restart hostA2, the center of the star.

        When XAPI stops on a host which shuts down or reboots, it sends a last heartbeat telling the master it is
        shutting down, so the master marks it as not live at once. The SDN controller must then elect another
        center, so that the other hosts keep their traffic during the reboot. Once hostA2 is up again, the SDN
        controller must plug its access PIF back (XAPI doesn't at boot) and wire it to the star again. The next
        full reconcile (plugin reload) must elect hostA2, the preferred center, again.
        """
        privnet = xpool_privnet_center_hostA2
        tunnels = privnet.tunnels()
        other_tunnels = [tunnel for tunnel in tunnels if tunnel.host.uuid != hostA2.uuid]
        netA, netB = privnet.networks
        vm1, vm2 = cloned_vm, cloned_vm_on_hostB1

        topology = wait_for_star(privnet, tunnels, "creation")
        center = topology.center()
        assert center is not None and center.host.uuid == hostA2.uuid, \
            f"the preferred center {hostA2} should be the center:\n{topology}"

        vif1 = vm1.create_vif(len(vm1.vifs()), network_uuid=netA.uuid)
        vif2 = vm2.create_vif(len(vm2.vifs()), network_uuid=netB.uuid)

        start_vms(hostA1, hostB1, vm1, vm2, vif1, vif2)
        check_traffic(hostA1, hostB1, vm1, vm2, privnet, "before the reboot")

        # Restart center hostA2
        hostA2.reboot()
        wait_for(lambda: not host_is_live(hostA1, hostA2), f"Wait for {hostA1} to mark {hostA2} as not live")

        # Elect new center
        topology = wait_for_star(privnet, other_tunnels, "center down")
        stale_legs = topology.stale_legs()
        assert len(stale_legs) == 0, f"No stale legs should remain in {topology}"
        new_center = topology.center()
        assert new_center is not None and new_center.host.uuid != hostA2.uuid, \
            f"another center should be elected while {hostA2} is down:\n{topology}"
        check_traffic(hostA1, hostB1, vm1, vm2, privnet, "center down")

        # hostA2 is up again
        hostA2.wait_for_host_up()
        hostA2.wait_for_ssh_reachable()
        hostA2.wait_for_xapi_enabled()
        if tunnel_encryption:
            # the ipsec_services fixture starts these services, but doesn't enable them at boot
            hostA2.ssh("systemctl start ipsec openvswitch-ipsec")

        wait_for(lambda: find_host(tunnels, hostA2).has_bridge(),
                 f"Wait for the SDN controller to plug the access PIF of {hostA2} back after its reboot",
                 timeout_secs=STAR_CONVERGENCE_TIMEOUT)
        wait_for_star(privnet, tunnels, "after the reboot")

        check_traffic(hostA1, hostB1, vm1, vm2, privnet, "after reboot")
