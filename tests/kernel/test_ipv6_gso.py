from __future__ import annotations

import pytest

import logging
from dataclasses import dataclass

from lib.host import Host
from lib.vm import VM

from .utils import KernelChecks, netns_cleanup

from typing import Generator

# Requirements:
# From --hosts parameter:
# - host(A1): any XCP-ng host with python3 and ethtool in dom0, and no SDN controller filtering its bridges.
# From --vm parameter:
# - A Linux VM with IPv6, and python3 or nc (busybox nc in Alpine is fine), resident on host(A1).
#
# IPv6 TSO with extension headers on devices that only advertise NETIF_F_IPV6_CSUM (upstream 864e3396976e "net: gso:
# Forbid IPv6 TSO with extensions on devices with only IPV6_CSUM", and its follow-up c4336a07eb6b "net: correctly
# handle tunneled traffic on IPV6_CSUM GSO fallback"). Netback VIFs are such devices. Without the fix, a TCP GSO
# packet carrying an IPv6 extension header is handed to the VIF unsegmented: skb_checksum_help() refuses it with a
# skb_warn_bad_offload() WARNING and the packet is dropped, so the connection crawls on retransmissions.
#
# A dom0 network namespace is plugged into the VM's bridge with a veth pair, which passes GSO packets on whole, and
# sends TCP to the VM over IPv6 ULAs, without and then with a destination options header. Both transfers must
# complete without retransmissions or kernel warnings. The VIF's average transmitted packet size must be above the
# MTU without extension header (the VIF still gets TSO packets, which is also what makes the second test meaningful)
# and at most the MTU with one (dom0 segments them in software).
#
# The tunnel part of the fix can't be exercised here: VIFs don't offload encapsulated traffic.

pytestmark = pytest.mark.small_vm

NS = 'xcpngtest-gso'
VETH_NS, VETH_BR = 'xcpngt-gso0', 'xcpngt-gso1'
NS_ADDR, VM_ADDR = 'fd99:199::1', 'fd99:199::2'
PORT = 5201
SIZE = 128 << 20
SECS = 60
ETH_HLEN = 14
VM_OUT = '/tmp/xcpngtest-gso.size'
# The receiver prints how many bytes it got, then closes the connection
VM_PY_RECV = ("import socket as S;s=S.socket(S.AF_INET6);s.setsockopt(S.SOL_SOCKET,S.SO_REUSEADDR,1);"
              f"s.bind(('::',{PORT}));s.listen(1);c=s.accept()[0];f=c.makefile('rb');"
              "print(sum(len(b) for b in iter(lambda:f.read(65536),b'')));c.close()")

@dataclass
class GsoSetup:
    checks: KernelChecks
    vm: VM
    vif: str  # dom0 name of the VM's VIF
    mtu: int
    receiver: str  # command run in the VM, printing the number of bytes received

    def vif_tx(self) -> tuple[int, int]:
        out = self.checks.host.ssh(f'cat /sys/class/net/{self.vif}/statistics/tx_bytes '
                                   f'/sys/class/net/{self.vif}/statistics/tx_packets')
        nbytes, npackets = out.split()
        return int(nbytes), int(npackets)

def vm_has(vm: VM, binary: str) -> bool:
    return vm.ssh(f'command -v {binary}', check=False, simple_output=False).returncode == 0

@pytest.fixture(scope='module')
def gso_setup(kernel_checks: KernelChecks, running_vm: VM) -> Generator[GsoSetup, None, None]:
    host: Host = kernel_checks.host
    vm = running_vm
    if vm.is_windows:
        pytest.skip("This test needs a Linux VM")
    if vm.get_residence_host().uuid != host.uuid:
        pytest.skip(f"The VM must run on {host}, whose dom0 sends the traffic")
    if not host.binary_exists('ethtool'):
        pytest.skip(f"ethtool is required in dom0 of {host}")
    if vm_has(vm, 'python3'):
        receiver = f'python3 -c "{VM_PY_RECV}"'
    elif vm_has(vm, 'nc'):
        receiver = f'nc -l -p {PORT} < /dev/null | wc -c'
    else:
        pytest.skip("python3 or nc is required in the VM")

    vif = vm.vifs()[0]
    vif_dev = f"vif{vm.param_get('dom-id')}.{vif.param_get('device')}"
    features = host.ssh(f'ethtool -k {vif_dev}')
    for feature in ('tx-checksum-ipv6: on', 'tx-tcp6-segmentation: on', 'tx-checksum-ip-generic: off'):
        if feature not in features:
            pytest.skip(f"{vif_dev} doesn't have '{feature}': the guest didn't negotiate IPv6 checksum and TSO "
                        "offloads, or the VIF isn't affected")
    network = vif.param_get('network-uuid')
    assert network is not None
    bridge = host.xe('network-param-get', {'uuid': network, 'param-name': 'bridge'})
    mtu = int(host.ssh(f'cat /sys/class/net/{vif_dev}/mtu'))
    mac = vif.mac_address().lower()
    iface = vm.ssh(f'for i in /sys/class/net/*; do [ "$(cat $i/address)" = {mac} ] && basename $i; done; true')
    assert iface, f"no interface with MAC {mac} in the VM"

    def cleanup() -> None:
        host.ssh(f'ovs-vsctl --if-exists del-port {bridge} {VETH_BR}; ip link del {VETH_BR}', check=False)
        netns_cleanup(host, NS)
        vm.ssh(f'ip -6 addr del {VM_ADDR}/64 dev {iface}; rm -f {VM_OUT}', check=False)

    cleanup()
    try:
        host.ssh(' && '.join([
            f'ip netns add {NS}',
            f'ip netns exec {NS} sysctl -qw net.ipv6.conf.all.disable_ipv6=0 net.ipv6.conf.default.disable_ipv6=0',
            f'ip link add {VETH_NS} mtu {mtu} type veth peer name {VETH_BR} mtu {mtu}',
            f'ip link set {VETH_NS} netns {NS}',
            f'ip -n {NS} link set lo up',
            f'ip -n {NS} addr add {NS_ADDR}/64 dev {VETH_NS} nodad',
            f'ip -n {NS} link set {VETH_NS} up',
            f'ovs-vsctl add-port {bridge} {VETH_BR}',
            f'ip link set {VETH_BR} up',
        ]))
        vm.ssh(f'echo 0 > /proc/sys/net/ipv6/conf/{iface}/disable_ipv6 && '
               f'echo 0 > /proc/sys/net/ipv6/conf/{iface}/accept_dad && '
               f'ip -6 addr add {VM_ADDR}/64 dev {iface}')
        # iputils may be too old for 'ping -6'
        host.ssh(f'ip netns exec {NS} sh -c "ping6 -c 3 -w 10 {VM_ADDR} || ping -6 -c 3 -w 10 {VM_ADDR}"')
        logging.info(f"[{host}] {VETH_BR} on {bridge}, sending to {vm} through {vif_dev} (MTU {mtu})")
        yield GsoSetup(kernel_checks, vm, vif_dev, mtu, receiver)
    finally:
        cleanup()

def transfer(setup: GsoSetup, exthdr: bool) -> float:
    """Send SIZE bytes from the namespace to the VM, check they all made it, return the VIF's average packet size."""
    vm = setup.vm
    vm.ssh(f'rm -f {VM_OUT}; ({setup.receiver}) > {VM_OUT}.tmp && mv {VM_OUT}.tmp {VM_OUT}', background=True)
    tx_bytes, tx_packets = setup.vif_tx()
    [stats] = setup.checks.run('ipv6-gso-send', VM_ADDR, PORT, SIZE, int(exthdr), SECS, netns=NS,
                               timeout=SECS + 30)
    tx_bytes, tx_packets = (n - prev for n, prev in zip(setup.vif_tx(), (tx_bytes, tx_packets)))

    received = vm.ssh(f'i=0; while [ ! -s {VM_OUT} ] && [ $i -lt 60 ]; do sleep 0.5; i=$((i + 1)); done; '
                      f'cat {VM_OUT} 2>/dev/null; true')
    assert received.strip() and int(received) == SIZE, f"the VM received {received} bytes instead of {SIZE}"
    segments = SIZE // stats['snd_mss']
    assert stats['total_retrans'] * 100 <= segments, \
        f"{stats['total_retrans']} retransmissions for {segments} segments: GSO packets are being dropped"
    avg = tx_bytes / max(tx_packets, 1)
    logging.info(f"{setup.vif}: {tx_packets} packets, {avg:.0f} bytes on average")
    return avg

def test_ipv6_tso_without_exthdr(gso_setup: GsoSetup) -> None:
    avg = transfer(gso_setup, exthdr=False)
    # Fails if the VIF never got TSO packets: then the test with an extension header would prove nothing
    assert avg > 2 * gso_setup.mtu, f"average packet size {avg:.0f} on {gso_setup.vif}: TSO not used"

def test_ipv6_tso_with_exthdr(gso_setup: GsoSetup) -> None:
    # Without the fix, also fails on the skb_warn_bad_offload() WARNING (no_kernel_errors fixture)
    avg = transfer(gso_setup, exthdr=True)
    assert avg <= gso_setup.mtu + ETH_HLEN, \
        f"average packet size {avg:.0f} on {gso_setup.vif}: packets with an extension header got TSO"
