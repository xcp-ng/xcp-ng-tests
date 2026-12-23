from __future__ import annotations

import pytest

import logging
import time
from concurrent.futures import ThreadPoolExecutor

from lib.commands import SSHCommandFailed
from lib.common import InterruptShield, wait_for
from lib.host import Host
from lib.network import Network
from lib.privnet import PrivateNetwork
from lib.tunnel import Tunnel
from lib.vm import VM
from lib.xo import xo_plugin_load, xo_plugin_unload

TCPDUMP_FILTERS = {
    ("gre", False): "proto 47",
    ("vxlan", False): "udp port 4789",
    ("gre", True): "esp",
    ("vxlan", True): "esp",
}

class TestSimple:
    @pytest.mark.small_vm
    def test_xpool(
        self,
        tunnel_protocol: str,
        tunnel_encryption: bool,
        xpool_privnet: PrivateNetwork,
        vm_with_tcpdump_scope_function: VM,
        vm_with_tcpdump_on_hostB1: VM,
        interrupt_shield: InterruptShield,
    ) -> None:
        """Test cross-pool private networks"""
        vm1, vm2 = vm_with_tcpdump_scope_function, vm_with_tcpdump_on_hostB1
        netA, netB = xpool_privnet.networks[0], xpool_privnet.networks[1]
        hostA1, hostB1 = netA.host, netB.host

        n1 = len(vm1.vifs())
        n2 = len(vm2.vifs())

        vif1 = vm1.create_vif(n1, network_uuid=netA.uuid)
        vif2 = vm2.create_vif(n2, network_uuid=netB.uuid)

        assert len(vm1.vifs()) == n1 + 1, "VM1 should have 1 more NICs"
        assert len(vm2.vifs()) == n2 + 1, "VM2 should have 1 more NICs"

        vm1.start(on=hostA1.name())
        vm2.start(on=hostB1.name())

        vm1.wait_for_vm_running_and_ssh_up()
        vm2.wait_for_vm_running_and_ssh_up()

        logging.info("Configuring local address on private network")
        vm1.ssh(f"ip addr add 10.0.0.1/24 dev eth{vif1.param_get('device')}")
        vm1.ssh(f"ip link set eth{vif1.param_get('device')} up")
        vm2.ssh(f"ip addr add 10.0.0.2/24 dev eth{vif2.param_get('device')}")
        vm2.ssh(f"ip link set eth{vif2.param_get('device')} up")

        tunnel = xpool_privnet.tunnel(hostA1)
        assert tunnel

        transPif = tunnel.transport_pif()
        transDevice = transPif.device()

        logging.info(f"Capture packets on {transDevice}")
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
            vm1.ssh("ping -c3 -w5 10.0.0.2")
            vm2.ssh("ping -c3 -w5 10.0.0.1")
            capture.result()

        vm1.shutdown(verify=True, force=True)
        vm2.shutdown(verify=True, force=True)
