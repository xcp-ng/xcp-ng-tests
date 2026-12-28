from __future__ import annotations

import pytest

import dataclasses
import itertools
import logging
import os
import tempfile
from argparse import Action, ArgumentParser, Namespace
from collections import defaultdict
from contextlib import contextmanager

import git
from cryptography.hazmat.primitives.serialization import SSHCertPrivateKeyTypes
from packaging import version

import lib.config as global_config
from lib import pxe
from lib.common import (
    Defer,
    DiskDevName,
    HostAddress,
    InterruptShield,
    callable_marker,
    is_uuid,
    parse_size,
    parse_volume_size,
    parse_write_cap,
    prefix_object_name,
    setup_formatted_and_mounted_disk,
    shortened_nodeid,
    teardown_formatted_and_mounted_disk,
    vm_image,
    wait_for,
)
from lib.host import Host
from lib.netutil import is_ipv6
from lib.pool import Pool
from lib.sr import SR
from lib.vbd import VBD
from lib.vdi import VDI
from lib.vm import VM, vm_cache_key_from_def
from lib.xo import _allow_xo_cli, xo_cli

# Import package-scoped fixtures. Although we need to define them in a separate file so that we can
# then import them in individual packages to fix the buggy package scope handling by pytest, we also
# need to import them in the global conftest.py so that they are recognized as fixtures.
from pkgfixtures import formatted_and_mounted_ext4_disk, sr_disk_wiped

from typing import Any, Generator, Iterable, Sequence

# Do we cache VMs?
try:
    from data import CACHE_IMPORTED_VM
except ImportError:
    CACHE_IMPORTED_VM = False
assert CACHE_IMPORTED_VM in [True, False]

class SplitCommaAction(Action):
    def __call__(self, parser: ArgumentParser, namespace: Namespace, values: str | Sequence[str] | None,
                 option_string: str | None = None) -> None:
        items = getattr(namespace, self.dest, None)
        if items is None:
            items = []
        if isinstance(values, str):
            items.extend([v.strip() for v in values.split(",") if v.strip()])
        setattr(namespace, self.dest, items)

# Ctrl+C doesn't interrupt a fixture setup or teardown in progress
pytest_plugins = ["lib.graceful_interrupt"]

# pytest hooks

def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--nest",
        action="store",
        default=None,
        help="XCP-ng or XS master of pool to use for nesting hosts under test",
    )
    parser.addoption(
        "--hosts",
        action="append",
        default=[],
        help="XCP-ng or XS list of master hosts (comma-separated)",
    )
    parser.addoption(
        "--vm",
        action="append",
        default=[],
        help="VM key or OVA URL for tests that require only one VM",
    )
    parser.addoption(
        "--second-network",
        action="store",
        default=None,
        help="UUID of second network in the A pool, NOT the management network"
    )
    parser.addoption(
        "--ignore-ssh-banner",
        action="store_true",
        default=False,
        help="Ignore SSH banners when SSH commands are executed"
    )
    parser.addoption(
        "--ssh-output-max-lines",
        action="store",
        default=20,
        help="Max lines to output in a ssh log (0 if no limit)"
    )
    parser.addoption(
        "--disks",
        action="append",
        default=[],
        help="HOST:DISKS to authorize for use by tests. "
             "DISKS is a possibly-empty comma-separated list. "
             "No mention of a given host authorizes use of all its disks."
    )
    parser.addoption(
        "--image-format",
        action=SplitCommaAction,
        default=[],
        help="Format of VDI to execute tests on."
        "Example: vhd,qcow2"
    )
    parser.addoption(
        "--volume-size",
        action="store",
        default="1GiB",
        help="Default volume size for tests."
             " Accepts sizes like '1GiB', '2.5TiB', or symbolic values 'VHD_MAX', 'QCOW2_MAX'."
             " 'FORMAT_MAX' resolves to the maximum for the test's image format."
    )
    parser.addoption(
        "--write-volume-cap",
        action="store",
        default="2GiB",
        help="Maximum amount of data written to a volume."
             " Accepts sizes like '1GiB', '2.5TiB', or symbolic values 'VHD_MAX', 'QCOW2_MAX'."
             " 'FORMAT_MAX' writes the full volume; a percentage like '50%%' resolves"
             " against the resolved --volume-size for the test's image format."
    )
    parser.addoption(
        "--write-volume-align",
        action="store",
        default="1",
        help="Block size to align span positions to when writing in volumes."
             " Accepts sizes like '512', '4KiB', '1MiB'. A value of 1 is equivalent to no alignment."
    )
    parser.addoption(
        "--no-fail-if-no-tests",
        action="store_true",
        default=False,
        help="Do not fail when no test is selected (exit code 0 instead of 5)"
    )
    parser.addoption(
        "--linstor-hosts-without-vg",
        action="append",
        default=[],
        help="List of hosts (comma-separated) that will skip VG creation during linstor tests."
             " Those are indexes starting from 1 (pool master).",
    )

def pytest_configure(config: pytest.Config) -> None:
    global_config.ignore_ssh_banner = config.getoption('--ignore-ssh-banner')
    ssh_output_max_lines = config.getoption('--ssh-output-max-lines')
    assert ssh_output_max_lines is not None
    global_config.ssh_output_max_lines = int(ssh_output_max_lines)
    volume_size = config.getoption('--volume-size')
    assert volume_size is not None
    global_config.set_volume_size(parse_volume_size(volume_size))
    write_volume_cap = config.getoption('--write-volume-cap')
    assert write_volume_cap is not None
    global_config.set_write_volume_cap(parse_write_cap(write_volume_cap))
    write_volume_align = config.getoption('--write-volume-align')
    assert write_volume_align is not None
    global_config.write_volume_align = parse_size(write_volume_align)

def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "vm_ref" in metafunc.fixturenames:
        vms = metafunc.config.getoption("vm")
        if not vms:
            vms = [None] # no --vm parameter does not mean skip the test, for us, it means use the default
        metafunc.parametrize("vm_ref", vms, indirect=True, scope="module")

    if "image_format" in metafunc.fixturenames:
        image_format = metafunc.config.getoption("image_format")
        assert image_format is not None
        if len(image_format) == 0:
            image_format = ["vhd"] # Not giving image-format will default to doing tests on vhd
        metafunc.parametrize("image_format", image_format, scope="session")


# Used to group tests together whenever possible and limit parametrized fixture
# "context switching" (needless teardown and setup of SRs, for example)
SCHEDULING_AXES: list[str] = [
    "image_format",
]

def get_axis(item: pytest.Item) -> str | None:
    callspec = getattr(item, "callspec", None)
    if callspec is None:
        return None
    value = None
    # To keep the ordering simple, the current assumption is that only one axis can be defined for a given test.
    # For reference, at the time of writing this, the only axis is image_format (qcow2 vs vhd),
    # attributed to any test requiring the image_format parametrized fixture.
    for axis in SCHEDULING_AXES:
        if axis in callspec.params:
            assert value is None, "we support at most one parametrized axis per test at the moment"
            value = callspec.getparam(axis)
    return value

def pytest_collection_modifyitems(items: list[pytest.Item], config: pytest.Config) -> None:
    """
    - Automatically mark tests based on fixtures they require.
      Check pytest.ini or pytest --markers for marker descriptions.
    - Regroup tests by axis (image_format) and by package (leaf directory)
    """
    markable_fixtures = [
        'uefi_vm',
        'unix_vm',
        'windows_vm',
        'hostA2',
        'hostB1',
        'unused_512B_disks',
        'unused_4k_disks',
        'hosts_with_xo',
    ]

    # -------------
    # Apply markers
    # -------------
    for item in items:
        fixturenames = getattr(item, 'fixturenames', ())
        for fixturename in markable_fixtures:
            if fixturename in fixturenames:
                item.add_marker(fixturename)

        if 'vm_ref' not in fixturenames:
            item.add_marker('no_vm')

        if item.get_closest_marker('multi_vms'):
            # multi_vms implies small_vm
            item.add_marker('small_vm')

    # -----------------------------------------------------
    # Build execution matrix: axis -> leaf package -> items
    # -----------------------------------------------------
    axis_ordering: dict[str | None, int] = defaultdict(int)
    # "None" gets the same order value as the first real axis, on purpose,
    # so that we may better retain initial test order.
    # For example, if we start with this test order:
    # 1. test_A: no axis
    # 2. test_B: image_format axis, giving us both test_B[vhd] and testB[qcow2]
    # 3. test_C: no axis
    # 4. test_D: image_format axis, giving us both test_D[vhd] and testD[qcow2]
    # We don't want all axis-less tests grouped at the beginning:
    #     test_A -> test_C -> test_B[vhd ] -> test_D[vhd] -> test_B[qcow2] -> test_D[qcow2]
    # Instead, we want to keep the intial order as much as possible:
    #     test_A -> test_B[vhd ] -> test_C -> test_D[vhd] -> test_B[qcow2] -> test_D[qcow2]
    # Here only the two QCOW2 tests get pushed to the back in order to limit context switching from VHD to QCOW2.
    axis_ordering[None] = 1

    for item in items:
        axis = get_axis(item)
        if axis not in axis_ordering:
            axis_ordering[axis] = len(axis_ordering) # 1 (same as None's order), then 2, etc.

    grouped: dict[int, dict[pytest.Package, list[pytest.Item]]] = defaultdict(lambda: defaultdict(list))

    # List the items in the order that pytest initially determined, and add extra grouping criteria.
    for item in items:
        axis_order = axis_ordering[get_axis(item)]
        package = item.getparent(pytest.Package)
        assert package is not None, f"item {item} must come from a package"
        grouped[axis_order][package].append(item)

    # Flatten back to a list of items
    new_items: list[pytest.Item] = [
        item
        for axis_order in sorted(grouped) # apply axis_ordering here
        for package in grouped[axis_order]
        for item in grouped[axis_order][package]
    ]
    items[:] = new_items


# BEGIN make test results visible from fixtures
# from https://docs.pytest.org/en/latest/example/simple.html#making-test-result-information-available-in-fixtures

# FIXME we may have to move this into lib/ if fixtures in sub-packages
# want to make use of this feature

PHASE_REPORT_KEY = pytest.StashKey[dict[str, pytest.TestReport]]()
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[Any]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    # execute all other hooks to obtain the report object
    rep = yield

    # store test results for each phase of a call, which can
    # be "setup", "call", "teardown"
    item.stash.setdefault(PHASE_REPORT_KEY, {})[rep.when] = rep

    return rep

# END make test results visible from fixtures

# BEGIN deferred xfail: xfail tests from checks done in session fixtures

# Out-of-tree kernel modules (test-ring0, extra *-module packages...) are
# not available yet for dom0 kernels from this version
KERNEL_MODULES_UNAVAILABLE_VERSION = "4.19.325"

# Session fixtures which check the host, and when the check fails, call
# set_deferred_xfail_reason() so that the tests depending on them are xfailed
DEFERRED_XFAIL_FIXTURES = (
    'xfail_kernel_modules_on_unsupported_kernel',
    'xfail_zfs_if_kmod_not_installable',
)
# fixture name -> xfail reason
DEFERRED_XFAIL_REASONS_KEY = pytest.StashKey[dict[str, str]]()

def set_deferred_xfail_reason(config: pytest.Config, fixture_name: str, reason: str) -> None:
    assert fixture_name in DEFERRED_XFAIL_FIXTURES, f"{fixture_name} missing from DEFERRED_XFAIL_FIXTURES"
    config.stash.setdefault(DEFERRED_XFAIL_REASONS_KEY, {})[fixture_name] = reason

def _deferred_xfail_reason(item: pytest.Item, fixturenames: Sequence[str]) -> str | None:
    reasons = item.config.stash.get(DEFERRED_XFAIL_REASONS_KEY, {})
    found = [reasons[name] for name in DEFERRED_XFAIL_FIXTURES if name in fixturenames and name in reasons]
    return '; '.join(found) or None

@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None, None, None]:
    """
    Add an xfail marker to tests depending on fixtures from DEFERRED_XFAIL_FIXTURES.

    pytest evaluates xfail markers before setting up fixtures, but the host can
    only be checked from a fixture (hosts may even be nested VMs created by one).
    Once the check is done, the marker is added before the setup of each test,
    so setup failures (package install, modprobe...) are reported as xfail too.
    The test running while the check is done is handled after its setup.
    """
    fixturenames: Sequence[str] = getattr(item, 'fixturenames', ())
    if not any(name in fixturenames for name in DEFERRED_XFAIL_FIXTURES):
        return (yield)

    reason = _deferred_xfail_reason(item, fixturenames)
    if reason is not None:
        item.add_marker(pytest.mark.xfail(reason=reason))
        return (yield)

    # The check is done during the setup of this very test, too late for
    # pytest to take an xfail marker into account if the setup fails.
    try:
        yield
    except Exception as e:
        reason = _deferred_xfail_reason(item, fixturenames)
        if reason is None:
            raise
        pytest.xfail(f"{reason}: setup failed with {type(e).__name__}: {e}")

    reason = _deferred_xfail_reason(item, fixturenames)
    if reason is not None:
        # The xfail markers are evaluated again before the call phase
        item.add_marker(pytest.mark.xfail(reason=reason))
    return None

# END deferred xfail

def pytest_sessionfinish(session: pytest.Session, exitstatus: int | pytest.ExitCode) -> None:
    if exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED \
            and session.config.getoption("--no-fail-if-no-tests"):
        session.exitstatus = pytest.ExitCode.OK


# fixtures

@pytest.fixture(scope='session')
def hosts(pytestconfig: pytest.Config) -> Generator[list[Host], None, None]:
    nested_list = []

    def setup_host(hostname_or_ip: str, *, config: pytest.Config | None = None) -> Host:
        host_vm = None
        if hostname_or_ip.startswith("cache://"):
            if config is None:
                raise RuntimeError("setup_host: a cache:// host requires --nest")
            nest_hostname = config.getoption("nest")
            if not nest_hostname:
                pytest.fail("--hosts=cache://... requires --nest parameter")
            nest = Pool(nest_hostname).master

            protocol, rest = hostname_or_ip.split(":", 1)
            host_vm = nest.import_vm(f"clone:{rest}", nest.main_sr_uuid())
            nested_list.append(host_vm)

            vif = host_vm.vifs()[0]
            mac_address = vif.mac_address()
            logging.info("Nested host has MAC %s", mac_address)

            host_vm.start()
            wait_for(host_vm.is_running, "Wait for nested host VM running")

            # catch host-vm IP address
            wait_for(lambda: pxe.arp_addresses_for(mac_address),
                     "Wait for DHCP server to see nested host in ARP tables",
                     timeout_secs=10 * 60)
            ips = pxe.arp_addresses_for(mac_address)
            logging.info("Nested host has IPs %s", ips)
            assert len(ips) == 1
            host_vm.ip = ips[0]

            wait_for(lambda: not os.system(f"nc -zw5 {host_vm.ip} 22"),
                     "Wait for ssh up on nested host", retry_delay_secs=5)

            hostname_or_ip = host_vm.ip

        pool = Pool(hostname_or_ip)
        h = pool.master
        return h

    def cleanup_hosts() -> None:
        for vm in nested_list:
            logging.info("Destroying nested host VM %s", vm.uuid)
            vm.destroy(verify=True)

    # a list of master hosts, each from a different pool
    hosts_args = pytestconfig.getoption("hosts")
    assert hosts_args is not None
    hosts_split = [hostlist.split(',') for hostlist in hosts_args]
    hostname_list = list(itertools.chain(*hosts_split))

    try:
        host_list = [setup_host(hostname_or_ip, config=pytestconfig)
                     for hostname_or_ip in hostname_list]
    except Exception:
        cleanup_hosts()
        raise

    if not host_list:
        pytest.fail("This test requires at least one --hosts parameter")
    yield host_list

    cleanup_hosts()

@pytest.fixture(scope='session')
def pools_hosts_by_name_or_ip(hosts: list[Host]) -> Generator[dict[HostAddress, Host], None, None]:
    """All hosts of all pools, each indexed by their hostname_or_ip."""
    yield {host.hostname_or_ip: host
           for pool_master in hosts
           for host in pool_master.pool.hosts
           }

@pytest.fixture(scope='session')
def registered_xo_cli() -> None:
    # The fixture is not responsible for establishing the connection.
    # We just check that xo-cli is currently registered
    try:
        old_allow_xo_cli = _allow_xo_cli(True)
        xo_cli('server.getAll')
        _allow_xo_cli(old_allow_xo_cli)
    except Exception as e:
        pytest.fail(f"Check for registered xo_cli failed: {e}")

@pytest.fixture(scope='session')
def hosts_with_xo(hosts: list[Host], registered_xo_cli: None) -> Generator[list[Host], None, None]:
    old_allow_xo_cli = _allow_xo_cli(True)
    for h in hosts:
        logging.info(">>> Connect host %s" % h)
        if not h.skip_xo_config:
            h.xo_server_add(h.user, h.password)
        else:
            h.xo_get_server_id()
        wait_for(h.xo_server_connected)
    yield hosts
    # teardown
    for h in hosts:
        if not h.skip_xo_config:
            logging.info("<<< Disconnect host %s" % h)
            h.xo_server_remove()
    _allow_xo_cli(old_allow_xo_cli)

@pytest.fixture(scope='session')
def hostA1(hosts: list[Host]) -> Generator[Host, None, None]:
    """ Master of first pool (pool A). """
    yield hosts[0]

@pytest.fixture(scope='session')
def host(hostA1: Host) -> Generator[Host, None, None]:
    """ Convenience fixture for hostA1. """
    yield hostA1

@pytest.fixture(scope='session')
def hostA2(hostA1: Host) -> Generator[Host, None, None]:
    """ Second host of pool A. """
    assert len(hostA1.pool.hosts) > 1, "A second host in first pool is required"
    _hostA2 = hostA1.pool.hosts[1]
    logging.info(">>> hostA2 present: %s" % _hostA2)
    yield _hostA2

@pytest.fixture(scope='session')
def hostB1(hosts: list[Host]) -> Generator[Host, None, None]:
    """ Master of second pool (pool B). """
    assert len(hosts) > 1, "A second pool is required"
    assert hosts[0].pool.uuid != hosts[1].pool.uuid
    _hostB1 = hosts[1]
    logging.info(">>> hostB1 present: %s" % _hostB1)
    yield _hostB1

@pytest.fixture(scope='session')
def host_at_least_8_3(host: Host) -> None:
    version_str = "8.3"
    if not host.xcp_version >= version.parse(version_str):
        pytest.skip(f"This test requires an XCP-ng >= {version_str} host")

@pytest.fixture(scope='session')
def host_less_than_8_3(host: Host) -> None:
    version_str = "8.3"
    if not host.xcp_version < version.parse(version_str):
        pytest.skip(f"This test requires an XCP-ng < {version_str} host")


@pytest.fixture(scope='function')
def xfail_on_xcpng_8_3(host: Host, request: pytest.FixtureRequest) -> None:
    """ Test that is relevant but expected to fail in current state of XCP-ng 8.3. """
    if host.xcp_version >= version.parse("8.3"):
        request.node.add_marker(pytest.mark.xfail)

@pytest.fixture(scope='session')
def xfail_kernel_modules_on_unsupported_kernel(host: Host, pytestconfig: pytest.Config) -> None:
    """
    Out-of-tree kernel modules (test-ring0, extra *-module packages...)
    are not available yet for dom0 kernels >= 4.19.325.

    Request this fixture before installing or loading such modules: every test
    depending on it, directly or through other fixtures, then gets an xfail marker
    (see the pytest_runtest_setup hook above), so that XPASS is still reported.
    """
    kernel_version = host.kernel_version()
    if kernel_version >= version.parse(KERNEL_MODULES_UNAVAILABLE_VERSION):
        set_deferred_xfail_reason(
            pytestconfig, 'xfail_kernel_modules_on_unsupported_kernel',
            f"Out-of-tree kernel modules are not available for kernel {kernel_version} "
            f"(>= {KERNEL_MODULES_UNAVAILABLE_VERSION})"
        )

@pytest.fixture(scope='session')
def xfail_zfs_if_kmod_not_installable(host: Host, pytestconfig: pytest.Config) -> None:
    """
    ZFS kernel modules may not be available for the running dom0 kernel.

    Request this fixture before installing or loading the zfs modules: when the
    kmod-zfs package cannot be installed, every test depending on this fixture,
    directly or through other fixtures, gets an xfail marker (see the
    pytest_runtest_setup hook above), so that XPASS is still reported.
    """
    if not host.can_install_packages(['kmod-zfs']):
        set_deferred_xfail_reason(
            pytestconfig, 'xfail_zfs_if_kmod_not_installable',
            f"kmod-zfs cannot be installed for kernel {host.ssh('uname -r')}"
        )

@pytest.fixture(scope='session')
def host_no_ipv6(host: Host) -> None:
    if is_ipv6(host.hostname_or_ip):
        pytest.skip("This test requires an IPv4 XCP-ng")

@pytest.fixture(scope="session")
def shared_sr(host: Host) -> Generator[SR, None, None]:
    sr = host.pool.first_shared_sr()
    assert sr, "No shared SR available on hosts"
    logging.info(">> Shared SR on host present: {} of type {}".format(sr.uuid, sr.get_type()))
    yield sr

@pytest.fixture(scope='session')
def local_sr_on_hostA1(hostA1: Host) -> Generator[SR, None, None]:
    """ A local SR on the pool's master. """
    srs = hostA1.local_vm_srs()
    assert len(srs) > 0, "a local SR is required on the pool's master"
    # use the first local SR found
    sr = srs[0]
    logging.info(">> local SR on hostA1 present: {} of type {}".format(sr.uuid, sr.get_type()))
    yield sr

@pytest.fixture(scope='session')
def local_sr_on_hostA2(hostA2: Host) -> Generator[SR, None, None]:
    """ A local SR on the pool's second host. """
    srs = hostA2.local_vm_srs()
    assert len(srs) > 0, "a local SR is required on the pool's second host"
    # use the first local SR found
    sr = srs[0]
    logging.info(">> local SR on hostA2 present: {} of type {}".format(sr.uuid, sr.get_type()))
    yield sr

@pytest.fixture(scope='session')
def local_sr_on_hostB1(hostB1: Host) -> Generator[SR, None, None]:
    """ A local SR on the second pool's master. """
    srs = hostB1.local_vm_srs()
    assert len(srs) > 0, "a local SR is required on the second pool's master"
    # use the first local SR found
    sr = srs[0]
    logging.info(">> local SR on hostB1 present: {} of type {}".format(sr.uuid, sr.get_type()))
    yield sr

@pytest.fixture(scope='session')
def disks(pytestconfig: pytest.Config, pools_hosts_by_name_or_ip: dict[HostAddress, Host]
          ) -> dict[Host, list[Host.BlockDeviceInfo]]:
    """Dict identifying names of all disks for on all hosts of first pool."""
    def _parse_disk_option(option_text: str) -> tuple[HostAddress, list[DiskDevName]]:
        parsed = option_text.split(sep=":", maxsplit=1)
        assert len(parsed) == 2, f"--disks option {option_text!r} is not <host>:<disk>[,<disk>]*"
        host_address, disks_string = parsed
        devices = disks_string.split(',') if disks_string else []
        return host_address, devices

    disks = pytestconfig.getoption("disks")
    assert disks is not None
    cli_disks = dict(_parse_disk_option(option_text)
                     for option_text in disks)

    def _host_disks(host: Host, hosts_cli_disks: list[DiskDevName] | None) -> Iterable[Host.BlockDeviceInfo]:
        """Filter host disks according to list from `--cli` if given."""
        host_disks = host.disks()
        # no disk specified = allow all
        if hosts_cli_disks is None:
            yield from host_disks
            return
        # check all disks in --disks=host:... exist
        for cli_disk in hosts_cli_disks:
            for disk in host_disks:
                if disk.name == cli_disk:
                    yield disk
                    break # names are unique, don't expect another one
            else:
                raise Exception(f"no {cli_disk!r} disk on host {host.hostname_or_ip}, "
                                f"has {','.join(disk.name for disk in host_disks)}")

    ret = {host: list(_host_disks(host, cli_disks.get(host.hostname_or_ip)))
           for host in pools_hosts_by_name_or_ip.values()
           }
    # Cross-host deduplication: a LUN in use on any host (same WWN) is unavailable on all hosts.
    # This matters for shared FC/iSCSI LUNs visible on multiple hosts simultaneously.
    # Note that local disks on nested hosts end up with the following WWNs:
    # - uuid.00000000-0000-0000-0000-000000000001
    # - uuid.00000000-0000-0000-0000-000000000002
    # - and so on
    # Those are obviously not shared among hosts, so we need to exclude them from `used_wwns`.
    # This is especially important for tests where one host has its system installed on disk 1,
    # and another host has its system installed on disk 1 and 2 using RAID1 (in this case, disk 2
    # of the first host **is** available although it shares the same WWN with disk 2 of host 2
    # which **is not** available). We can safely assume that any disk with a WWN starting with
    # "uuid.00000000-0000-0000-0000-" comes from a local disk on a nested host, and consequently
    # are never shared with other hosts. As such, we can exclude them from `used_wwns` so that
    # they are not incorrectly detected as shared.
    used_wwns = {
        disk.wwn
        for host_disks in ret.values()
        for disk in host_disks
        if disk.wwn and not disk.available and not disk.wwn.startswith("uuid.00000000-0000-0000-0000-")
    }
    if used_wwns:
        logging.debug("cross-host used WWNs: %s", used_wwns)
        ret = {
            host: [
                dataclasses.replace(disk, available=False) if (disk.wwn and disk.wwn in used_wwns) else disk
                for disk in host_disks
            ]
            for host, host_disks in ret.items()
        }
    # LUNs reserved for lvmohba/lvmoiscsi: sort them to the end so they are
    # only picked if no other disk is available.
    reserved_wwns: set[str] = set()
    try:
        import data
        for key in ('LVMOHBA_DEVICE_CONFIG', 'LVMOISCSI_DEVICE_CONFIG'):
            cfg = getattr(data, key, None)
            if isinstance(cfg, dict):
                scsiid = cfg.get('SCSIid', '').lower().removeprefix('0x')
                if len(scsiid) >= 16:
                    reserved_wwns.add(scsiid[:16])
    except ImportError:
        pass
    if reserved_wwns:
        logging.debug("reserved WWNs (lvmohba/lvmoiscsi): %s", reserved_wwns)
        ret = {
            host: sorted(host_disks, key=lambda d: d.wwn in reserved_wwns)
            for host, host_disks in ret.items()
        }
    logging.debug("disks collected: %s", {host.hostname_or_ip: value for host, value in ret.items()})
    return ret

@pytest.fixture(scope='session')
def unused_512B_disks(disks: dict[Host, list[Host.BlockDeviceInfo]]
                      ) -> dict[Host, list[Host.BlockDeviceInfo]]:
    """Dict identifying names of all 512-bytes-blocks disks for on all hosts of first pool."""
    ret = {host: [disk for disk in host_disks
                  if disk.log_sec == 512 and disk.available]
           for host, host_disks in disks.items()
           }
    logging.debug("available disks collected: %s", {host.hostname_or_ip: value for host, value in ret.items()})
    return ret

@pytest.fixture(scope='session')
def unused_4k_disks(disks: dict[Host, list[Host.BlockDeviceInfo]]
                    ) -> dict[Host, list[Host.BlockDeviceInfo]]:
    """Dict identifying names of all 4K-blocks disks for on all hosts of first pool."""
    ret = {host: [disk for disk in host_disks
                  if disk.log_sec == 4096 and disk.available]
           for host, host_disks in disks.items()
           }
    logging.debug("available 4k disks collected: %s", {host.hostname_or_ip: value for host, value in ret.items()})
    return ret

@pytest.fixture(scope='session')
def pool_with_unused_512B_disk(host: Host, unused_512B_disks: dict[Host, list[Host.BlockDeviceInfo]]) -> Pool:
    """Returns the first pool, ensuring all hosts have at least one unused 512-bytes-blocks disk."""
    for h in host.pool.hosts:
        assert h in unused_512B_disks
        assert unused_512B_disks[h], f"host {h} does not have any unused 512B-block disk"
    return host.pool

@pytest.fixture(scope='module')
def vm_ref(request: pytest.FixtureRequest) -> str:
    ref = request.param

    if ref is None:
        # get default VM from test if there's one
        marker = request.node.get_closest_marker("default_vm")
        if marker is not None:
            ref = marker.args[0]
            logging.info(">> No VM specified on CLI. Using default: %s.", ref)
        else:
            # global default
            logging.info(">> No VM specified on CLI, and no default found in test definition. Using global default.")
            ref = 'mini-linux-x86_64-bios'

    if is_uuid(ref) or ref.startswith('http'):
        return ref
    else:
        return vm_image(ref)

@pytest.fixture(scope="module")
def imported_vm(host: Host, vm_ref: str) -> Generator[VM, None, None]:
    if is_uuid(vm_ref):
        vm_orig = VM(vm_ref, host)
        name = vm_orig.name()
        logging.info(">> Reuse VM %s (%s) on host %s" % (vm_ref, name, host))
    else:
        vm_orig = host.import_vm(vm_ref, host.main_sr_uuid(), use_cache=CACHE_IMPORTED_VM)

    if CACHE_IMPORTED_VM:
        # Clone the VM before running tests, so that the original VM remains untouched
        logging.info(">> Clone cached VM before running tests")
        vm = vm_orig.clone()
    else:
        vm = vm_orig

    yield vm
    # teardown
    if CACHE_IMPORTED_VM or not is_uuid(vm_ref):
        logging.info("<< Destroy VM")
        vm.destroy(verify=True)

@pytest.fixture(scope="session")
def tests_git_revision() -> Generator[str, None, None]:
    """
    Get the git revision string for this tests repo.

    Use of this fixture means impacted tests cannot run unless all
    modifications are commited.
    """
    test_repo = git.Repo(".")
    assert not test_repo.is_dirty(), "test repo must not be dirty"
    yield test_repo.head.commit.hexsha

@pytest.fixture(scope="function")
def create_vms(request: pytest.FixtureRequest, host: Host, tests_git_revision: str) -> Generator[list[VM], None, None]:
    """
    Returns list of VM objects created from `vm_definitions` marker.

    `vm_definitions` marker test author to specify one or more VMs, by
    giving for each VM one `dict`, or a callable taking fixtures as
    arguments and returning such a `dict`.

    Mandatory keys:
    - `name`: name of the VM to create (str)
    - `template`: name (or UUID) of template to use (str)

    Optional keys: see example below

    Example:
    -------
    > @pytest.mark.vm_definitions(
    >     dict(name="vm1", template="Other install media"),
    >     dict(name="vm2",
    >          template="CentOS 7",
    >          params=(
    >              dict(param_name="memory-static-max", value="4GiB"),
    >              dict(param_name="HVM-boot-params", key="order", value="dcn"),
    >          ),
    >          vdis=[dict(name="vm 2 system disk",
    >                     size="100GiB",
    >                     device="xvda",
    >                     userdevice="0",
    >                     )],
    >          cd_vbd=dict(device="xvdd", userdevice="3"),
    >          vifs=(dict(index=0, network_name=NETWORKS["MGMT"]),
    >                dict(index=1, network_uuid=NETWORKS["MYNET_UUID"]),
    >          ),
    >     ))
    > def test_foo(create_vms):
    >    ...

    Example:
    -------
    > @pytest.mark.dependency(depends=["test_foo"])
    > @pytest.mark.vm_definitions(dict(name="vm1", image_test="test_foo", image_vm="vm2"))
    > def test_bar(create_vms):
    >    ...

    """
    marker = request.node.get_closest_marker("vm_definitions")
    if marker is None:
        raise Exception("No vm_definitions marker specified.")

    vm_defs: list[dict[str, Any]] = []
    for vm_def in marker.args:
        vm_def = callable_marker(vm_def, request)
        assert "name" in vm_def
        assert "template" in vm_def or "image_test" in vm_def
        if "template" in vm_def:
            assert "image_test" not in vm_def
            # FIXME should check optional vdis contents
        # FIXME should check for extra args
        vm_defs.append(vm_def)

    vms: list[VM] = []
    vdis: list[VDI] = []
    vbds: list[VBD] = []
    try:
        for vm_def in vm_defs:
            if "template" in vm_def:
                _create_vm(request, vm_def, host, vms, vdis, vbds)
            elif "image_test" in vm_def:
                _vm_from_cache(request, vm_def, host, vms, tests_git_revision)
        yield vms

        # request.node is an "item" because this fixture has "function" scope
        report = request.node.stash.get(PHASE_REPORT_KEY, None)
        if report is None:
            # user interruption during setup
            logging.warning("test setup result not available: not exporting VMs")
        elif report["setup"].failed:
            logging.warning("setting up a test failed or skipped: not exporting VMs")
        elif ("call" not in report) or report["call"].failed:
            logging.warning("executing test failed or skipped: not exporting VMs")
        else:
            # record this state
            for vm_def, vm in zip(vm_defs, vms):
                nodeid = shortened_nodeid(request.node.nodeid)
                vm.save_to_cache(f"{nodeid}-{vm_def['name']}-{tests_git_revision}")

    except Exception:
        logging.error("exception caught...")
        raise

    finally:
        for vbd in vbds:
            logging.info("<< Destroy VBD %s", vbd.uuid)
            vbd.destroy()
        for vdi in vdis:
            logging.info("<< Destroy VDI %s", vdi.uuid)
            vdi.destroy()
        for vm in vms:
            logging.info("<< Destroy VM %s", vm.uuid)
            vm.destroy(verify=True)

def _vm_name(request: pytest.FixtureRequest, vm_def: dict[str, Any]) -> str:
    return f"{vm_def['name']} in {request.node.nodeid}"

def _create_vm(
    request: pytest.FixtureRequest, vm_def: dict[str, Any], host: Host, vms: list[VM], vdis: list[VDI], vbds: list[VBD]
) -> None:
    vm_name = _vm_name(request, vm_def)
    vm_template = vm_def["template"]

    logging.info("Installing VM %r from template %r", vm_name, vm_template)

    vm = host.vm_from_template(vm_name, vm_template)

    # VM is now created, make sure we clean it up on any subsequent failure
    vms.append(vm)

    if "vdis" in vm_def:
        for vdi_def in vm_def["vdis"]:
            sr = SR(host.main_sr_uuid(), host.pool)
            vdi = sr.create_vdi(vdi_def["name"], vdi_def["size"])
            vdis.append(vdi)
            # connect to VM
            vbd = vm.create_vbd(vdi_def["device"], vdi.uuid)
            vbds.append(vbd)
            vbd.param_set(param_name="userdevice", value=vdi_def["userdevice"])

    if "cd_vbd" in vm_def:
        vm.create_cd_vbd(**vm_def["cd_vbd"])

    if "vifs" in vm_def:
        for vif_def in vm_def["vifs"]:
            vm.create_vif(vif_def["index"],
                          network_uuid=vif_def.get("network_uuid", None),
                          network_name=vif_def.get("network_name", None))

    if "params" in vm_def:
        for param_def in vm_def["params"]:
            logging.info("Setting param %s", param_def)
            vm.param_set(**param_def)

        # Update the `is_uefi` attribute, as it might now be out-of-date due to the params above
        vm.is_uefi = vm.param_get('HVM-boot-params', 'firmware', accept_unknown_key=True) == 'uefi'

def _vm_from_cache(
    request: pytest.FixtureRequest, vm_def: dict[str, Any], host: Host, vms: list[VM], tests_hexsha: str
) -> None:
    base_vm = host.cached_vm(vm_cache_key_from_def(vm_def, request.node.nodeid, tests_hexsha),
                             sr_uuid=host.main_sr_uuid())
    if base_vm is None:
        raise RuntimeError("No cache found")

    # Clone the VM before running tests, so that the original VM remains untouched
    logging.info("Cloning VM from cache")
    vm = base_vm.clone(name=prefix_object_name(_vm_name(request, vm_def)))

    vms.append(vm)

@pytest.fixture(scope="module")
def started_vm(imported_vm: VM) -> VM:
    vm = imported_vm
    # may be already running if we skipped the import to use an existing VM
    if not vm.is_running():
        vm.start()
    wait_for(vm.is_running, '> Wait for VM running')
    wait_for(vm.try_get_and_store_ip, "> Wait for VM IP", timeout_secs=5 * 60)
    return vm
    # no teardown

@pytest.fixture(scope="module")
def running_vm(started_vm: VM) -> VM:
    vm = started_vm
    wait_for(vm.is_ssh_up, "> Wait for VM SSH up")
    return vm

@pytest.fixture(scope='module')
def unix_vm(imported_vm: VM) -> Generator[VM, None, None]:
    vm = imported_vm
    if vm.is_windows:
        pytest.skip("This test is only compatible with unix VMs.")
    yield vm

@pytest.fixture(scope="module")
def running_unix_vm(unix_vm: VM, running_vm: VM) -> VM:
    return running_vm
    # no teardown

@pytest.fixture(scope='module')
def windows_vm(imported_vm: VM) -> Generator[VM, None, None]:
    vm = imported_vm
    if not vm.is_windows:
        pytest.skip("This test is only compatible with Windows VMs.")
    yield vm

@pytest.fixture(scope='module')
def uefi_vm(imported_vm: VM) -> Generator[VM, None, None]:
    vm = imported_vm
    if not vm.is_uefi:
        pytest.skip('This test requires an UEFI VM')
    yield vm

@pytest.fixture(scope='session')
def additional_repos(request: pytest.FixtureRequest, hosts: list[Host]) -> Generator[list[str], None, None]:
    if request.param is None:
        yield []
        return

    repo_file = '/etc/yum.repos.d/xcp-ng-additional-tester.repo'
    url_list = request.param.split(',')

    with tempfile.NamedTemporaryFile('wt') as temp:
        for id, url in enumerate(url_list):
            temp.write("""[xcp-ng-tester-{}]
name=XCP-ng Tester {}
baseurl={}
enabled=1
gpgcheck=0
""".format(id, id, url))
        temp.flush()

        for host in hosts:
            for host_ in host.pool.hosts:
                host_.scp(temp.name, repo_file)

    yield url_list

    for host in hosts:
        for host_ in host.pool.hosts:
            host_.ssh('rm -f {repo_file}')

@pytest.fixture(scope='session')
def second_network(pytestconfig: pytest.Config, host: Host) -> str:
    network_uuids = pytestconfig.getoption("second_network")
    assert network_uuids is not None
    if len(network_uuids) != 1:
        pytest.fail("This test requires exactly one --second-network parameter!")
    network_uuid = network_uuids[0]
    pif_uuid = host.xe('pif-list', {'host-uuid': host.uuid, 'network-uuid': network_uuid}, minimal=True)
    if not pif_uuid:
        pytest.fail("The provided --second-network UUID doesn't exist or doesn't have a PIF on master host")
    ipv6 = (host.xe('pif-param-get', {'uuid': pif_uuid, 'param-name': 'primary-address-type'}) == "IPv6")
    ip = host.xe('pif-param-get', {'uuid': pif_uuid, 'param-name': 'IPv6' if ipv6 else 'IP'})
    if not ip:
        pytest.fail("The provided --second-network has a PIF but no IP")
    if network_uuid == host.management_network():
        pytest.fail("--second-network must NOT be the management network")
    return network_uuid

@pytest.fixture(scope='module')
def nfs_iso_device_config() -> dict[str, Any]:
    return global_config.sr_device_config("NFS_ISO_DEVICE_CONFIG", required=['location'])

@pytest.fixture(scope='module')
def cifs_iso_device_config() -> dict[str, Any]:
    return global_config.sr_device_config("CIFS_ISO_DEVICE_CONFIG")

@pytest.fixture(scope='module')
def nfs_iso_sr(host: Host, nfs_iso_device_config: dict[str, Any]) -> Generator[SR, None, None]:
    """ A NFS ISO SR. """
    sr = host.sr_create('iso', "ISO-NFS-SR-test", nfs_iso_device_config, shared=True, verify=True)
    yield sr
    # teardown
    sr.forget()

@pytest.fixture(scope='function')
def exit_on_fistpoint(host: Host) -> Generator[None, None, None]:
    from lib.fistpoint import FistPoint
    logging.info(">> Enabling exit on fistpoint")
    FistPoint.enable_exit_on_fistpoint(host)
    yield
    logging.info("<< Disabling exit on fistpoint")
    FistPoint.disable_exit_on_fistpoint(host)

@pytest.fixture(scope='module')
def cifs_iso_sr(host: Host, cifs_iso_device_config: dict[str, Any]) -> Generator[SR, None, None]:
    """ A Samba/CIFS SR. """
    sr = host.sr_create('iso', "ISO-CIFS-SR-test", cifs_iso_device_config, shared=True, verify=True)
    yield sr
    # teardown
    sr.forget()

@pytest.fixture()
def defer(request: pytest.FixtureRequest) -> Defer:
    """
    A Go-inspired cleanup fixture that registers functions to be executed
    after the test completes.

    This fixture provides a functional alternative to 'yield' fixtures and
    'try...finally' blocks. It is particularly useful for managing resources
    that must remain 'alive' during post-mortem debugging (e.g., --pdb), as
    registered finalizers only execute after the debugger session exits.

    Execution Order:
        Finalizers are executed in LIFO (Last-In, First-Out) order. The last
        function deferred will be the first one executed during teardown.

    Usage:
        def test_example(defer):
            resource = create_resource()
            defer(lambda: resource.cleanup())

            # If an assertion fails here, 'resource' is still available
            # for inspection in --pdb.
            assert resource.is_valid()

    Args:
        request: The internal pytest request object used to register finalizers.

    Returns:
        The 'request.addfinalizer' method, allowing for immediate registration
        of teardown logic.
    """
    return request.addfinalizer

@pytest.fixture()
def interrupt_shield(defer: Defer) -> InterruptShield:
    """
    Shield a step of a test from Ctrl+C, like a fixture setup (see lib/graceful_interrupt.py).

    When a test creates a resource, or changes a setting, a Ctrl+C before its
    cleanup is registered would leave it behind. Within the shielded step, a
    first Ctrl+C doesn't interrupt the step: the session ends once the step is
    done, and the cleanups registered with `defer` run as usual.

    Usage:
        def test_example(interrupt_shield):
            with interrupt_shield() as defer:
                resource = create_resource()
                defer(lambda: resource.cleanup())

            # Interrupted here as usual by Ctrl+C: the cleanup still runs.
            assert resource.is_valid()

    Keep the step to creating a resource (or changing a setting) and registering
    its cleanup: only a second Ctrl+C interrupts it.

    Returns:
        A context manager shielding the step, and giving the 'defer' fixture
        to register its cleanups.
    """
    # Not imported before pytest_plugins loads it
    from lib.graceful_interrupt import shielded

    @contextmanager
    def shield() -> Generator[Defer, None, None]:
        with shielded():
            yield defer
    return shield
