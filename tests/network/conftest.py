from __future__ import annotations

import pytest

import json
import logging
from contextlib import contextmanager

from rpm_version import Evr  # type: ignore[import-untyped]

from data import HOST_FREE_NICS
from lib.bond import Bond
from lib.common import PackageManagerEnum, safe_split, wait_for
from lib.host import Host
from lib.network import Network
from lib.pif import PIF
from lib.privnet import PrivateNetwork
from lib.tunnel import Tunnel
from lib.vlan import VLAN
from lib.vm import VM
from lib.xo import xo_cli, xo_plugins

from typing import Generator, Literal, TypeAlias

XCP9_OVS_VERSION = '3.4'

@pytest.fixture(scope='package')
def host_no_sdn_controller(host: Host) -> Generator[Host, None, None]:
    """ An XCP-ng with no SDN controller. """
    sdn_configured: list[dict[str, str | bool | dict[str, str]]] = []

    for uuid in safe_split(host.xe('sdn-controller-list', minimal=True), ','):
        logging.info(f"Forgetting sdn-controller: {uuid}")

        sdn_configured.append({
            'protocol': host.xe('sdn-controller-param-get', {'uuid': uuid, 'param-name': 'protocol'}),
            'address': host.xe('sdn-controller-param-get', {'uuid': uuid, 'param-name': 'address'}),
            'tcp-port': host.xe('sdn-controller-param-get', {'uuid': uuid, 'param-name': 'port'}),
        })

        host.xe('sdn-controller-forget', {'uuid': uuid})

    # when using sdn-controller, we are usually using OpenFlow11 only
    # but allow-id is using OpenFlow10 and it fails to sets rules if OpenFlow11 is enabled only.
    # use --if-exists as list-br output contains also fake-bridge
    host.ssh("set -o pipefail; ovs-vsctl list-br "
             "| xargs -n1 -d '\n' -r -I{} ovs-vsctl --if-exists add bridge {} protocols OpenFlow10")

    yield host

    host.ssh("set -o pipefail; ovs-vsctl list-br "
             "| xargs -n1 -d '\n' -r -I{} ovs-vsctl --if-exists remove bridge {} protocols OpenFlow10")

    for cfg in sdn_configured:
        logging.info("Re-introducing sdn-controller")
        host.xe('sdn-controller-introduce', cfg)

@pytest.fixture(scope='package')
def hosts_with_traffic_rules(hosts_with_xo: list[Host]) -> Generator[list[Host], None, None]:
    """A list of XCP-ng hosts with proper traffic rules configuration."""
    hosts = hosts_with_xo

    # check XO: check sdn-controller plugin (loaded + minimal version)
    minimal = Evr.parse("1.3.0")

    plugins = xo_plugins(id='sdn-controller')
    if len(plugins) == 0:
        pytest.fail("This test requires XO with sdn-controller plugin")
    if not plugins[0].loaded:
        pytest.fail("This test requires XO with sdn-controller plugin loaded")
    if minimal > Evr.parse(plugins[0].version):
        pytest.fail(f"This test requires XO with at least sdn-controller version {minimal}")

    # check host: xcp-ng-xapi-plugins minimal version
    minimal = Evr.parse("xcp-ng-xapi-plugins-1.17.0")

    def host_with_xcp_ng_xapi_plugins(host: Host) -> None:
        # get the package version
        packages = json.loads(host.xe('host-call-plugin', {
            'host-uuid': host.uuid,
            'plugin': 'updater.py',
            'fn': 'query_installed',
            'args:packages': 'xcp-ng-xapi-plugins',
        }, minimal=True))

        return minimal <= Evr.parse(packages.get('xcp-ng-xapi-plugins', ''))

    hosts = list(filter(host_with_xcp_ng_xapi_plugins, hosts))
    if len(hosts) == 0:
        pytest.fail(f"This test requires hosts with at least xcp-ng-xapi-plugins version {minimal}")

    # check XO: check sdn-controller configuration: should be using xapi-plugin method for OpenFlow rules
    def host_with_xapiplugin(host: Host) -> bool:
        # the key 'xo:sdn-controller:of-method' is present since cycle XO 6.5c 2026-05-14 (xo-lite v0.21.0)
        of_method = host.pool.param_get(
            'other-config',
            key='xo:sdn-controller:of-method',
            accept_unknown_key=True,
        )

        # if sdn-controller was never activated, the property is uninitialized
        return (of_method is None) or (of_method == 'xapi-plugin')

    hosts = list(filter(host_with_xapiplugin, hosts))
    if len(hosts) == 0:
        pytest.fail("This test requires XO to use of-method=xapi-plugin "
                    "(see https://docs.xen-orchestra.com/xo5/configuration#sdn-controller-mode)")

    yield hosts


@contextmanager
def clone_with_tcpdump(base_vm: VM) -> Generator[VM, None, None]:
    logging.info("Preparing VM with tcpdump installed")
    vm = base_vm.clone(name=f"{base_vm.name()} with tcpdump")
    try:
        vm.start()
        vm.wait_for_vm_running_and_ssh_up()

        # install tcpdump
        pkg_mgr = vm.detect_package_manager()
        if pkg_mgr == PackageManagerEnum.APK:
            vm.ssh("apk add tcpdump")
        elif pkg_mgr == PackageManagerEnum.APT_GET:
            vm.ssh("apt-get install tcpdump")
        elif pkg_mgr == PackageManagerEnum.YUM:
            vm.ssh("yum install tcpdump")
        elif pkg_mgr == PackageManagerEnum.DNF:
            vm.ssh("dnf install tcpdump")
        else:
            pytest.fail("Package manager '%s' not supported" % pkg_mgr)

        vm.shutdown(verify=True)
        yield vm
    finally:
        vm.destroy()

# a clone of imported_vm in which we've added tcpdump
# not to be used by tests directly
@pytest.fixture(scope='module')
def vm_with_tcpdump_scope_module(imported_vm: VM) -> Generator[VM, None, None]:
    with clone_with_tcpdump(imported_vm) as vm:
        yield vm

@pytest.fixture(scope='function')
def vm_with_tcpdump_scope_function(vm_with_tcpdump_scope_module: VM) -> Generator[VM, None, None]:
    vm = vm_with_tcpdump_scope_module.clone(name=f"{vm_with_tcpdump_scope_module.name()} for tests")
    yield vm
    vm.destroy()

# same as vm_with_tcpdump_scope_module, on the second pool
# not to be used by tests directly
@pytest.fixture(scope='module')
def vm_with_tcpdump_on_hostB1_scope_module(imported_vm_on_hostB1: VM) -> Generator[VM, None, None]:
    with clone_with_tcpdump(imported_vm_on_hostB1) as vm:
        yield vm

@pytest.fixture(scope='function')
def vm_with_tcpdump_on_hostB1(vm_with_tcpdump_on_hostB1_scope_module: VM) -> Generator[VM, None, None]:
    base_vm = vm_with_tcpdump_on_hostB1_scope_module
    vm = base_vm.clone(name=f"{base_vm.name()} for tests")
    yield vm
    vm.destroy()


# ---- Bond ----
@pytest.fixture(scope='function')
def bond_lacp(host: Host, empty_network: Network) -> Generator[Bond, None, None]:
    if len(HOST_FREE_NICS) < 2:
        pytest.fail("This fixture needs at least 2 free NICs")

    pifs = []
    logging.info(f"bond: resolve PIFs on {host.hostname_or_ip} using \
        {[(pif.network_uuid(), pif.param_get('device')) for pif in host.pifs()]}")
    for name in HOST_FREE_NICS[0:2]:
        [pif] = host.pifs(device=name)
        pifs.append(pif)

    bond = host.create_bond(empty_network, pifs, mode="lacp")
    yield bond
    bond.destroy()

@pytest.fixture(scope='function')
def bond_activebackup(host: Host, empty_network: Network) -> Generator[Bond, None, None]:
    if len(HOST_FREE_NICS) < 2:
        pytest.fail("This fixture needs at least 2 free NICs")

    pifs = []
    logging.info(f"bond: resolve PIFs on {host.hostname_or_ip} using \
        {[(pif.network_uuid(), pif.param_get('device')) for pif in host.pifs()]}")
    for name in HOST_FREE_NICS[0:2]:
        [pif] = host.pifs(device=name)
        pifs.append(pif)

    bond = host.create_bond(empty_network, pifs, mode="active-backup")
    yield bond
    bond.destroy()

@pytest.fixture(scope='function')
def bond_balanceslb(host: Host, empty_network: Network) -> Generator[Bond, None, None]:
    if len(HOST_FREE_NICS) < 2:
        pytest.fail("This fixture needs at least 2 free NICs")

    pifs = []
    logging.info(f"bond: resolve PIFs on {host.hostname_or_ip} using \
        {[(pif.network_uuid(), pif.param_get('device')) for pif in host.pifs()]}")
    for name in HOST_FREE_NICS[0:2]:
        [pif] = host.pifs(device=name)
        pifs.append(pif)

    bond = host.create_bond(empty_network, pifs, mode="balance-slb")
    yield bond
    bond.destroy()


# ---- Network ----
@pytest.fixture(scope='function')
def empty_network(host: Host) -> Generator[Network, None, None]:
    net = host.create_network(label="empty_network for tests")

    yield net

    for vif_uuid in net.vif_uuids():
        host.xe("vif-unplug", {
            'uuid': vif_uuid,
        })

    net.destroy()


# ---- Tunnel ----
@pytest.fixture(params=["gre", "vxlan"])
def tunnel_protocol(request: pytest.FixtureRequest) -> str:
    return request.param

@pytest.fixture(params=[False, True])
def tunnel_encryption(request: pytest.FixtureRequest) -> bool:
    return request.param


# TODO When python > 3.12 is adopted switch to: type T = dict[str, Literal[True]]
IpsecServices: TypeAlias = dict[str, Literal[True]]

def start_ipsec_services(host: Host) -> IpsecServices:
    logging.info(f"Starting ipsec services on {host.name()}")
    # check system requirements
    services: IpsecServices = {}
    if not host.is_package_installed("openvswitch-ipsec"):
        services["installed-openvswitch-ipsec"] = True
        if host.check_packages_available(["openvswitch-ipsec"]):
            # xcp8
            host.yum_install(["openvswitch-ipsec"])
        elif host.check_packages_available([f"openvswitch{XCP9_OVS_VERSION}-ipsec"]):
            # xcp9
            host.yum_install([f"openvswitch{XCP9_OVS_VERSION}-ipsec"])
        else:
            logging.error("No openvswitch-ipsec package found")
    if not host.service_started("ipsec"):
        services["service-ipsec"] = True
        host.ssh("systemctl start ipsec")
    if not host.service_started("openvswitch-ipsec"):
        services["service-openvswitch-ipsec"] = True
        host.ssh("systemctl start openvswitch-ipsec")

    wait_for(lambda h=host: h.service_started("openvswitch-ipsec"),
             f"openvswitch-ipsec up on {host.name()}", timeout_secs=60)

    return services

def stop_ipsec_services(host: Host, services: IpsecServices) -> None:
    logging.info(f"Stopping ipsec services on {host.name()}")
    # remove installed dependencies
    if "service-openvswitch-ipsec" in services:
        host.ssh("systemctl stop openvswitch-ipsec")
    if "service-ipsec" in services:
        host.ssh("systemctl stop ipsec")
    if "installed-openvswitch-ipsec" in services:
        if host.check_packages_available(["openvswitch-ipsec"]):
            host.yum_remove(["openvswitch-ipsec"])
        elif host.check_packages_available([f"openvswitch{XCP9_OVS_VERSION}-ipsec"]):
            host.yum_remove([f"openvswitch-{XCP9_OVS_VERSION}-ipsec"])
        else:
            logging.error("No openvswitch-ipsec package found")

@pytest.fixture
def ipsec_services(
        hosts_with_xo: list[Host], tunnel_encryption: bool) -> Generator[None, None, None]:
    """
    Start IPsec services once the tunnel exists; stopped before the tunnel is destroyed.
    """
    if not tunnel_encryption:
        yield
        return
    ipsec = []
    for host_with_xo in hosts_with_xo:
        pool = host_with_xo.pool
        for host in pool.hosts:
            services = start_ipsec_services(host)
            ipsec.append((host, services))
    yield
    for host, services in ipsec:
        stop_ipsec_services(host, services)

@pytest.fixture
def intrapool_privnet(hosts_with_xo: list[Host],
                      tunnel_protocol: Literal['gre', 'vxlan'],
                      tunnel_encryption: bool,
                      ipsec_services: None
                      ) -> Generator[PrivateNetwork, None, None]:
    """A private network contained in a single pool"""
    host = hosts_with_xo[0]
    privnet = PrivateNetwork.create(name='test-privnet-intra',
                                    pifs=[host.management_pif()],
                                    encapsulation=tunnel_protocol,
                                    encrypted=tunnel_encryption
                                    )
    yield privnet
    privnet.destroy()


@pytest.fixture
def xpool_privnet(hosts_with_xo: list[Host],
                  tunnel_protocol: Literal['gre', 'vxlan'],
                  tunnel_encryption: bool,
                  ipsec_services: None
                  ) -> Generator[PrivateNetwork, None, None]:
    """A cross-pool private network"""
    privnet = PrivateNetwork.create(name='test-privnet-xpool',
                                    pifs=[host.management_pif() for host in hosts_with_xo],
                                    encapsulation=tunnel_protocol,
                                    encrypted=tunnel_encryption
                                    )
    yield privnet
    privnet.destroy()

@pytest.fixture
def xpool_privnet_center_hostA2(hosts_with_xo: list[Host],
                                hostA2: Host,
                                tunnel_protocol: Literal['gre', 'vxlan'],
                                tunnel_encryption: bool,
                                ipsec_services: None
                                ) -> Generator[PrivateNetwork, None, None]:
    """A cross-pool private network whose preferred center is hostA2"""
    privnet = PrivateNetwork.create(name='test-privnet-center',
                                    pifs=[host.management_pif() for host in hosts_with_xo],
                                    encapsulation=tunnel_protocol,
                                    encrypted=tunnel_encryption,
                                    preferred_center=hostA2,
                                    )
    yield privnet
    privnet.destroy()

@pytest.fixture
def xpool_privnet_center_hostA1(hosts_with_xo: list[Host],
                                hostA1: Host,
                                tunnel_protocol: Literal['gre', 'vxlan'],
                                tunnel_encryption: bool,
                                ipsec_services: None
                                ) -> Generator[PrivateNetwork, None, None]:
    """A cross-pool private network whose preferred center is hostA1: hostA2 is a non-center host"""
    privnet = PrivateNetwork.create(name='test-privnet-center-hostA1',
                                    pifs=[host.management_pif() for host in hosts_with_xo],
                                    encapsulation=tunnel_protocol,
                                    encrypted=tunnel_encryption,
                                    preferred_center=hostA1,
                                    )
    yield privnet
    privnet.destroy()

def migrate_running_vms(source: Host, target: Host) -> None:
    """Live-migrate the VMs of the host."""
    vms = safe_split(source.xe('vm-list', {
        'params': 'uuid',
        'power-state': 'running',
        'resident-on': source.uuid,
        'is-control-domain': False,
    }, minimal=True))
    for uuid in vms:
        vm = VM(uuid, source)
        logging.info(f"Migrate VM {uuid} to {target.uuid}")
        vm.migrate(target)

@pytest.fixture
def hostA2_out_of_poolA(hostA1: Host, hostA2: Host) -> Generator[Host, None, None]:
    """
    - Make hostA1 the master of the pool
    - Migrate running VMS on hostA2 to hostA1
    - Eject hostA2 from pool A
    - Join hostA2 back at the end
    """
    pool = hostA1.pool

    migrate_running_vms(hostA2, hostA1)

    logging.info(f"> Eject {hostA2} from pool {hostA1}")
    pool.eject_host(hostA2)
    yield hostA2
    if hostA2.uuid not in pool.hosts_uuids():
        logging.info(f"< Join {hostA2} back to pool {hostA1}")
        hostA2.join_pool(pool)


@pytest.fixture
def hostA2_back_in_poolA(hostA1: Host, hostA2: Host) -> Generator[Host, None, None]:
    """
    For tests which eject hostA2 from pool A themselves: join it back at the end if it isn't in pool A anymore.

    Request it before the private network fixture, so that hostA2 joins pool A again after the private network is
    destroyed.
    """
    yield hostA2
    pool = hostA1.pool
    if hostA2.uuid not in pool.hosts_uuids():
        logging.info(f"< Join {hostA2} back to pool {hostA1}")
        hostA2.join_pool(pool)


@pytest.fixture
def xpool_privnet_without_hostA2(hosts_with_xo: list[Host],
                                 hostA2_out_of_poolA: Host,
                                 tunnel_protocol: Literal['gre', 'vxlan'],
                                 tunnel_encryption: bool,
                                 ipsec_services: None
                                 ) -> Generator[PrivateNetwork, None, None]:
    """A cross-pool VXLAN private network, created while hostA2 isn't part of pool A."""
    privnet = PrivateNetwork.create(name='test-privnet-join',
                                    pifs=[host.management_pif() for host in hosts_with_xo],
                                    encapsulation=tunnel_protocol,
                                    encrypted=tunnel_encryption,
                                    )
    yield privnet
    privnet.destroy()


# ---- VLAN ----
@pytest.fixture
def vlan(host: Host, empty_network: Network) -> Generator[VLAN, None, None]:
    logging.info(f"vlan: resolve PIF on {host.hostname_or_ip} using \
        {[(pif.network_uuid(), pif.param_get('device')) for pif in host.pifs()]}")

    if len(HOST_FREE_NICS) < 1:
        pytest.fail("This fixture needs at least 1 free NICs")

    # randomly chosen tag
    vlan_tag = 42

    [pif] = host.pifs(device=HOST_FREE_NICS[0])
    vlan = host.create_vlan(empty_network, pif, vlan_tag)
    yield vlan
    vlan.destroy()
