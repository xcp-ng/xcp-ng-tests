from __future__ import annotations

import pytest

import logging
import time
from concurrent.futures import ThreadPoolExecutor

from lib.commands import SSHCommandFailed
from lib.common import InterruptShield, wait_for
from lib.host import Host
from lib.network import Network
from lib.tunnel import Tunnel
from lib.vm import VM

TCPDUMP_FILTERS = {
    ("gre", False): "proto 47",
    ("vxlan", False): "udp port 4789",
    ("gre", True): "esp",
    ("vxlan", True): "esp",
}

class TestSimple:
    @pytest.mark.small_vm
    def test_private_network(
        self,
        tunnel_protocol: str,
        tunnel_encryption: bool,
        tunnel: Tunnel,
        vm_with_tcpdump_scope_function: VM,
        interrupt_shield: InterruptShield,
    ) -> None:
        # Peer1 of the tunnel
        hostA1 = tunnel.host
        # Peer2 connected to the tunnel
        hostA2 = hostA1.pool.first_host_that_isnt(hostA1)
        assert hostA2 is not None, "A second host in the pool is required for tunneling"

        network = Network(hostA1, tunnel.access_pif().network_uuid())
        logging.info(f"pifs={network.pif_uuids()}")

        network.pif_uuids()

        logging.info(f"host1={hostA1.name()} host2={hostA2.name()}")

        with interrupt_shield() as defer:
            vm1 = vm_with_tcpdump_scope_function.clone()
            defer(lambda: vm1.destroy())
        with interrupt_shield() as defer:
            vm2 = vm_with_tcpdump_scope_function.clone()
            defer(lambda: vm2.destroy())

        n1 = len(vm1.vifs())
        n2 = len(vm2.vifs())
        # put one vif in the Tunnel
        vif_1_1 = vm1.create_vif(n1, network_uuid=network.uuid)
        vif_2_1 = vm2.create_vif(n2, network_uuid=network.uuid)

        assert len(vm1.vifs()) == n1 + 1, "VM1 should have 1 more NICs"
        assert len(vm2.vifs()) == n2 + 1, "VM2 should have 1 more NICs"
        assert len(network.vif_uuids()) == 2, "network have 2 VIFs"

        vm1.start(on=hostA1.name())
        vm2.start(on=hostA2.name())

        vm1.wait_for_vm_running_and_ssh_up()
        vm2.wait_for_vm_running_and_ssh_up()

        logging.info("Configuring local address on private network")
        vm1.ssh(f"ip addr add 10.0.0.1/24 dev eth{vif_1_1.param_get('device')}")
        vm1.ssh(f"ip link set eth{vif_1_1.param_get('device')} up")
        vm2.ssh(f"ip addr add 10.0.0.2/24 dev eth{vif_2_1.param_get('device')}")
        vm2.ssh(f"ip link set eth{vif_2_1.param_get('device')} up")

        transPif = tunnel.transport_pif().device()

        logging.info(f"Capture packets on {transPif}")
        tcpdump_filter = TCPDUMP_FILTERS[(tunnel_protocol, tunnel_encryption)]

        # Capture a single packet (exit code 0) or timeout (exit code 124)
        with ThreadPoolExecutor(max_workers=1) as executor:
            # Starts tcpdump in the background: exit 0 = packet captured,
            # 124 = timeout, so SSHCommandFailed is raised in the thread
            capture = executor.submit(
                hostA1.ssh,
                f"timeout 20s tcpdump -ni {transPif} '{tcpdump_filter}' -c 1",
            )

            # Let tcpdump start
            time.sleep(1)

            logging.info("Ping VMs")
            vm1.ssh("ping -c3 -w5 10.0.0.2")
            vm2.ssh("ping -c3 -w5 10.0.0.1")
            capture.result()

        vm1.shutdown(verify=True, force=True)
        vm2.shutdown(verify=True, force=True)
