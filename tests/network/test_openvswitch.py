from __future__ import annotations

import pytest

import logging
import re

from lib.common import InterruptShield
from lib.host import Host
from lib.vm import VM

from . import tcpdump

# Requirements:
# From --hosts parameter:
# - host(A1): XCP-ng host whose ovs-vswitchd has at least 2 handler threads (depends on dom0 vCPUs, 4+ vCPUs by default)
# From --vm parameter
# - A VM to import

RE_SEQNUM = re.compile(r"\bseq\s+(\d+)")

#
# test_packets_ordering: see XCPNG-4174 for detail
#
# A switch (virtual or not) is expected to follow the frame-ordering requirement of the IEEE 802.1 MAC service.
# It was found that on XCP-ng 8.3, OpenvSwitch does not comply for the first packets of a flow
# that is not in the kernel datapath: ovs-vswitchd processes them in userspace before it installs the flow.
#
# In this test, we are checking that communication between the dom0 and a VM (on one virtual bridge) keeps the ordering.
# dom0 is sending ICMP echo-request packets to the VM (with monotonic sequence number), and we are checking the received
# packets on the VM are in the same order.
#

# send COUNT packets in burst (grouped so no interval)
test_packets_ordering_COUNT = 30

@pytest.mark.small_vm
def test_packets_ordering(
    host: Host,
    vm_with_tcpdump_scope_function: VM,
    interrupt_shield: InterruptShield,
) -> None:
    vm = vm_with_tcpdump_scope_function

    mode = host.ssh("ovs-appctl dpif-netlink/dispatch-mode")
    n_handlers = int(host.ssh("cat /proc/$(pidof ovs-vswitchd)/task/*/comm | grep -c '^handler'"))
    logging.info(f"ovs dispatch mode: '{mode}', handlers: {n_handlers}")
    if n_handlers < 2:
        pytest.fail("packet reordering needs at least 2 OVS handler threads to exhibit a possible failure")

    # ensure the VM is running on the same host to test dom0 <-(bridge)-> VM, and nothing more
    vm.start(on=host.name())
    vm.wait_for_vm_running_and_ssh_up()

    assert vm.ip  # the VM started

    # keep track of icmp-echo packets received
    with tcpdump(
        interrupt_shield,
        "traffic.pcap",
        vm,
        "eth0",
        f"icmp[icmptype] == icmp-echo and dst host {vm.ip}",
    ):
        # remove all kernel datapath flows, so the burst misses the flow cache
        host.ssh("ovs-appctl revalidator/purge")

        # sending burst packets to the VM
        logging.info(f"Sending {test_packets_ordering_COUNT} packets in burst")
        host.ssh(f"ping -l {test_packets_ordering_COUNT} -c {test_packets_ordering_COUNT} {vm.ip}")

    # get the tcpdump output and extract the ICMP seqnum
    output = vm.ssh("tcpdump -n -r traffic.pcap")
    received = []
    for icmp_request in output.splitlines():
        m = RE_SEQNUM.search(icmp_request)
        if m:
            received.append(int(m.group(1)))

    expected = list(range(1, test_packets_ordering_COUNT + 1))
    if received != expected:
        pytest.fail(f"VM received packets out of order: {received}")
