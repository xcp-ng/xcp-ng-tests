import pytest

import logging
import ssl
import xmlrpc.client
from uuid import uuid4

from data import HOST_DEFAULT_PASSWORD, ISO_IMAGES, NETWORKS
from lib import commands, installer
from lib.common import InterruptShield, wait_for
from lib.installer import AnswerFile, InstallerVM
from lib.pool import Pool
from lib.vdi import VDI
from lib.vm import VM

from typing import Any, Generator

assert "MGMT" in NETWORKS

# Requirements:
# - one XCP-ng host capable of nested virt, with an ISO SR, and a default SR
# - the "small_vm" ISO must have in authorized_keys a SSH key accepted by the
#   ssh server in the installed host version (7.x and earlier reject current
#   ssh-rsa keys, a public ssh-ed25519 key listed in TEST_SSH_PUBKEY should be
#   there)

def xapi_enable_ssh(ip: str) -> bool:
    """
    Enable SSH on the host with XAPI's host.enable_ssh: False while XAPI isn't ready, to retry.

    In SSH auto mode (xapi >= 25.27, on by default in XCP-ng 9), xapi-ssh-monitor stops sshd while
    XAPI is healthy. host.enable_ssh starts sshd, and turns the auto mode off for good. XAPI before
    25.21 doesn't know the call, and doesn't stop sshd.
    """
    # The host certificate is self-signed
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    # Any: XAPI calls return dicts, which the proxy's typing doesn't know
    api: Any = xmlrpc.client.ServerProxy(f"https://{ip}/", context=context)
    try:
        login = api.session.login_with_password("root", HOST_DEFAULT_PASSWORD, "1.0", "xcp-ng-tests")
        if login["Status"] != "Success":
            logging.debug("XAPI login failed: %s", login["ErrorDescription"])
            return False
        session = login["Value"]
        try:
            host, = api.host.get_all(session)["Value"]
            result = api.host.enable_ssh(session, host)
        finally:
            api.session.logout(session)
    except (OSError, xmlrpc.client.ProtocolError) as e:
        logging.debug("XAPI not reachable: %s", e)
        return False
    if result["Status"] == "Success" or result["ErrorDescription"][0] == "MESSAGE_METHOD_UNKNOWN":
        return True
    raise AssertionError(f"host.enable_ssh failed: {result['ErrorDescription']}")

@pytest.fixture
def helper_vm_with_plugged_disk(running_vm: VM, create_vms: list[VM]) -> Generator[VM, None, None]:
    helper_vm = running_vm
    host_vm, = create_vms

    all_vdis = [VDI(uuid, host=host_vm.host) for uuid in host_vm.vdi_uuids()]
    disk_vdis = [vdi for vdi in all_vdis if not vdi.readonly()]

    vbds = [helper_vm.create_vbd(str(n + 1), vdi.uuid) for n, vdi in enumerate(disk_vdis)]
    try:
        for vbd in vbds:
            vbd.plug()

        yield helper_vm

    finally:
        for vbd in reversed(vbds):
            vbd.unplug()
            vbd.destroy()

@pytest.mark.dependency()
class TestNested:
    @pytest.mark.parametrize("local_sr", ("nosr", "ext", "lvm"))
    @pytest.mark.parametrize("package_source", ("iso", "net"))
    @pytest.mark.parametrize("iso_version", (
        "90nightly",
        "83nightly", "830net",
        "830",
        "82nightly",
        "821.1",
        "81", "80", "76", "75",
        "xs8", "ch821.1",
        "xs70",
    ))
    @pytest.mark.parametrize("firmware", ("uefi", "bios"))
    @pytest.mark.vm_definitions(
        lambda firmware: dict(
            name="vm1",
            template="Other install media",
            params=(
                # dict(param_name="", value=""),
                dict(param_name="memory-static-max", value="4GiB"),
                dict(param_name="memory-dynamic-max", value="4GiB"),
                dict(param_name="memory-dynamic-min", value="4GiB"),
                dict(param_name="VCPUs-max", value="2"),
                dict(param_name="VCPUs-at-startup", value="2"),
                dict(param_name="platform", key="exp-nested-hvm", value="true"), # FIXME < 8.3 host?
                dict(param_name="platform", key="nested-virt", value="true"), # FIXME >= 8.3 host?
                dict(param_name="HVM-boot-params", key="order", value="dc"),
            ) + {
                "uefi": (
                    dict(param_name="HVM-boot-params", key="firmware", value="uefi"),
                    dict(param_name="platform", key="device-model", value="qemu-upstream-uefi"),
                ),
                "bios": (
                    # Rather than the default RTL8139, whose driver 8139cp can lock a CPU up in a nested
                    # dom0 receiving the packages of a network install, until it panics (UEFI has e1000)
                    dict(param_name="platform", key="nic_type", value="e1000"),
                ),
            }[firmware],
            vdis=[
                dict(name="vm1 system disk", size="100GiB", device="xvda", userdevice="0"),
                dict(name="vm1 extra disk", size="50GiB", device="xvdb", userdevice="1")
            ],
            cd_vbd=dict(device="xvdd", userdevice="3"),
            vifs=[dict(index=0, network_name=NETWORKS["MGMT"])],
        ))
    @pytest.mark.answerfile.with_args(
        lambda system_disks_names, local_sr, package_source, iso_version: AnswerFile("INSTALL")
        .top_setattr({} if local_sr == "nosr" else {"sr-type": local_sr})
        .top_append(
            {"iso": {"TAG": "source", "type": "local"},
             "net": {"TAG": "source", "type": "url",
                     "CONTENTS": ISO_IMAGES[iso_version].get("net-url")},  # type: ignore
             }[package_source],
            {"TAG": "admin-interface", "name": "ens4" if iso_version.startswith("9") else "eth0", "proto": "dhcp"},
            {"TAG": "primary-disk",
             "guest-storage": "no" if local_sr == "nosr" else "yes",
             "CONTENTS": system_disks_names[0]},
        ))
    def test_install(self, vm_booted_with_installer: InstallerVM, system_disks_names: list[str],
                     firmware: str, iso_version: str, package_source: str, local_sr: str) -> None:
        installer.monitor_install(vm_booted_with_installer)

    @pytest.mark.usefixtures("xcpng_chained")
    @pytest.mark.parametrize("local_sr", ("nosr", "ext", "lvm"))
    @pytest.mark.parametrize("package_source", ("iso", "net"))
    @pytest.mark.parametrize("machine", ("host1", "host2"))
    @pytest.mark.parametrize("version", (
        "90nightly",
        "83nightly", "830net",
        "830",
        "82nightly",
        "821.1",
        "81", "80",
        "76", "75",
        "xs8", "ch821.1",
        "xs70",
    ))
    @pytest.mark.parametrize("firmware", ("uefi", "bios"))
    @pytest.mark.continuation_of.with_args(
        lambda version, firmware, local_sr, package_source: [dict(
            vm="vm1",
            image_test=f"TestNested::test_install[{firmware}-{version}-{package_source}-{local_sr}]")])
    @pytest.mark.small_vm
    def test_tune_firstboot(self, create_vms: list[VM], helper_vm_with_plugged_disk: VM,
                            firmware: str, version: str, machine: str, local_sr: str, package_source: str) -> None:
        helper_vm = helper_vm_with_plugged_disk

        helper_vm.ssh("mount /dev/xvdb1 /mnt")
        try:
            # hostname
            logging.info("Setting hostname to %r", machine)
            helper_vm.ssh(f'echo {machine} > /mnt/etc/hostname')
            # UUIDs
            logging.info("Randomizing UUIDs")
            helper_vm.ssh(
                f'''sed -i -e "/^INSTALLATION_UUID=/ s/.*/INSTALLATION_UUID='{uuid4()}'/" -e "/^CONTROL_DOMAIN_UUID=/ s/.*/CONTROL_DOMAIN_UUID='{uuid4()}'/" /mnt/etc/xensource-inventory''' # noqa
            )
            helper_vm.ssh("grep UUID /mnt/etc/xensource-inventory")
        finally:
            helper_vm.ssh("umount /dev/xvdb1")

    def _test_firstboot(self, create_vms: list[VM], interrupt_shield: InterruptShield, mode: str, *,
                        machine: str = 'DEFAULT', is_restore: bool = False) -> None:
        host_vm = create_vms[0]

        # succession of insta/upg/rst operations
        split_mode = mode.split("-")
        if is_restore:
            # restore: back to previous installed version
            expected_rel_id = split_mode[-3]
        else:
            expected_rel_id = split_mode[-1]
        expected_rel = {
            "90nightly": "8.99.0",
            "83nightly": "8.3.0",
            "830net": "8.3.0",
            "830": "8.3.0",
            "82nightly": "8.2.1",
            "821.1": "8.2.1",
            "81": "8.1.0",
            "80": "8.0.0",
            "76": "7.6.0",
            "75": "7.5.0",
            #
            "xs8": "8.4.0",
            "ch821.1": "8.2.1",
            "xs70": "7.0.0-125380c",
        }[expected_rel_id]

        # determine version info from `mode`
        if expected_rel_id.startswith("xs"):
            expected_dist = "XenServer"
        elif expected_rel_id.startswith("ch"):
            expected_dist = "CitrixHypervisor"
        else:
            expected_dist = "XCP-ng"

        def cleanup() -> None:
            if not host_vm.is_halted():
                host_vm.shutdown(force=True)

        with interrupt_shield() as defer:
            # Registered first: covers a failed start too
            defer(cleanup)
            host_vm.start()
        wait_for(host_vm.is_running, "Wait for host VM running")

        ip = wait_for(lambda: installer.login_banner_ip(host_vm),
                      "Wait for the IP address in the login banner on the serial line",
                      timeout_secs=10 * 60)
        logging.info("Host VM has IP %s", ip)
        host_vm.ip = ip

        wait_for(lambda: xapi_enable_ssh(ip), "Wait for XAPI to enable SSH on Host VM",
                 retry_delay_secs=5, timeout_secs=10 * 60)
        wait_for(
            lambda: commands.local_cmd(
                ["nc", "-zw5", ip, "22"], check=False).returncode == 0,
            "Wait for ssh back up on Host VM", retry_delay_secs=5, timeout_secs=4 * 60)

        logging.info("Checking installed version (expecting %r %r)",
                     expected_dist, expected_rel)
        # What lsb_release -si/-sr gives, without it (missing in XCP-ng 9)
        name, lsb_rel = commands.ssh(ip, '. /etc/os-release && echo "$NAME" && echo "$VERSION"').splitlines()
        lsb_dist = name.replace(" ", "")
        assert (lsb_dist, lsb_rel) == (expected_dist, expected_rel)

        # pool master must be reachable here
        pool = Pool(ip)

        # Master should be available now that the pool is instanciated
        assert pool.master.is_enabled()

        if lsb_rel in ["8.2.1", "8.3.0", "8.4.0", "8.99.0"]:
            SERVICES = ["control-domain-params-init",
                        "network-init",
                        "storage-init",
                        "generate-iscsi-iqn",
                        "create-guest-templates",
                        ]
            STAMPS_DIR = "/var/lib/misc"
            STAMPS = [f"ran-{service}" for service in SERVICES]
        elif lsb_rel in ["7.0.0-125380c", "7.5.0", "7.6.0", "8.0.0", "8.1.0"]:
            SERVICES = ["xs-firstboot"]
            STAMPS_DIR = "/etc/firstboot.d/state"
            STAMPS = [
                "10-prepare-storage",
                "15-set-default-storage",
                "20-udev-storage",
                "25-multipath",
                "40-generate-iscsi-iqn",
                "50-prepare-control-domain-params",
                "60-upgrade-likewise-to-pbis",
                "90-flush-pool-db",
                "95-legacy-logrotate",
                "99-remove-firstboot-flag",
            ]
            if lsb_rel in ["7.0.0-125380c"]:
                STAMPS += [
                    "61-regenerate-old-templates",
                ]
            if lsb_rel in ["7.5.0", "7.6.0", "8.0.0", "8.1.0"]:
                STAMPS += [
                    "05-prepare-networking",
                    "60-import-keys",
                    "62-create-guest-templates",
                ]
            if lsb_rel in ["8.0.0", "8.1.0"]:
                STAMPS += [
                    "80-common-criteria",
                ]
        else:
            raise AssertionError(f"Unhandled LSB release {lsb_rel!r}")
        # check for firstboot issues
        # FIXME: flaky, must check logs extraction on failure
        stamp = ''
        try:
            for stamp in sorted(STAMPS):
                wait_for(lambda: pool.master.ssh(f'test -e {STAMPS_DIR}/{stamp}',
                                                 check=False, simple_output=False,
                                                 ).returncode == 0,
                         f"Wait for {stamp} stamp")
        except TimeoutError:
            logging.warning("investigating lack of %s service stamp", stamp)
            for service in SERVICES:
                out = pool.master.ssh(f'systemctl status {service}', check=False)
                logging.warning("service status: %s", out)
                out = pool.master.ssh(f'grep -r {service} /var/log', check=False)
                logging.warning("in logs: %s", out)
            raise

        logging.info("Powering off pool master")

        # use "poweroff" because "reboot" would cause the IP and
        # SSH to be checked before host is down, and require
        # ssh retries
        pool.master.ssh("nohup sh -c 'sleep 2 && poweroff' >/dev/null 2>&1 &")

        wait_for(host_vm.is_halted, "Wait for host VM halted")

    @pytest.mark.usefixtures("xcpng_chained")
    @pytest.mark.parametrize("local_sr", ("nosr", "ext", "lvm"))
    @pytest.mark.parametrize("package_source", ("iso", "net"))
    @pytest.mark.parametrize("machine", ("host1", "host2"))
    @pytest.mark.parametrize("version", (
        "90nightly",
        "83nightly", "830net",
        "830",
        "82nightly",
        "821.1",
        "81", "80",
        "76", "75",
        "xs8", "ch821.1",
        "xs70",
    ))
    @pytest.mark.parametrize("firmware", ("uefi", "bios"))
    @pytest.mark.continuation_of.with_args(
        lambda firmware, version, machine, local_sr, package_source: [
            dict(vm="vm1",
                 image_test=("TestNested::test_tune_firstboot"
                             f"[None-{firmware}-{version}-{machine}-{package_source}-{local_sr}]"))])
    def test_boot_inst(self, create_vms: list[VM], interrupt_shield: InterruptShield,
                       firmware: str, version: str, machine: str, package_source: str, local_sr: str) -> None:
        self._test_firstboot(create_vms, interrupt_shield, version, machine=machine)

    @pytest.mark.usefixtures("xcpng_chained")
    @pytest.mark.parametrize("local_sr", ("nosr", "ext", "lvm"))
    @pytest.mark.parametrize("package_source", ("iso", "net"))
    @pytest.mark.parametrize("machine", ("host1", "host2"))
    @pytest.mark.parametrize(("orig_version", "iso_version"), [
        ("90nightly", "90nightly"),
        ("83nightly", "83nightly"),
        ("830", "83nightly"),
        ("821.1", "83nightly"),
        ("81", "83nightly"),
        ("80", "83nightly"),
        ("xs8", "83nightly"),
        ("ch821.1", "83nightly"),
        ("830net", "830net"), # FIXME
        ("82nightly", "82nightly"),
        ("821.1", "82nightly"),
        ("821.1", "821.1"),
    ])
    @pytest.mark.parametrize("firmware", ("uefi", "bios"))
    @pytest.mark.continuation_of.with_args(
        lambda firmware, orig_version, machine, package_source, local_sr: [dict(
            vm="vm1",
            image_test=f"TestNested::test_boot_inst[{firmware}-{orig_version}-{machine}-{package_source}-{local_sr}]")])
    @pytest.mark.answerfile.with_args(
        lambda system_disks_names, package_source, iso_version: AnswerFile("UPGRADE").top_append(
            {"iso": {"TAG": "source", "type": "local"},
             "net": {"TAG": "source", "type": "url",
                     "CONTENTS": ISO_IMAGES[iso_version].get('net-url')},  # type: ignore
             }[package_source],
            {"TAG": "existing-installation",
             "CONTENTS": system_disks_names[0]},
        ))
    def test_upgrade(self, vm_booted_with_installer: InstallerVM, system_disks_names: list[str],
                     firmware: str, orig_version: str, iso_version: str, machine: str,
                     package_source: str, local_sr: str) -> None:
        installer.monitor_install(vm_booted_with_installer)

    @pytest.mark.usefixtures("xcpng_chained")
    @pytest.mark.parametrize("local_sr", ("nosr", "ext", "lvm"))
    @pytest.mark.parametrize("package_source", ("iso", "net"))
    @pytest.mark.parametrize("machine", ("host1", "host2"))
    @pytest.mark.parametrize("mode", (
        "90nightly-90nightly",
        "83nightly-83nightly",
        "830-83nightly",
        "821.1-83nightly",
        "81-83nightly",
        "80-83nightly",
        "xs8-83nightly",
        "ch821.1-83nightly",
        "830net-830net",
        "82nightly-82nightly",
        "821.1-82nightly",
        "821.1-821.1",
    ))
    @pytest.mark.parametrize("firmware", ("uefi", "bios"))
    @pytest.mark.continuation_of.with_args(
        lambda firmware, mode, machine, package_source, local_sr: [dict(
            vm="vm1",
            image_test=(f"TestNested::test_upgrade[{firmware}-{mode}-{machine}-{package_source}-{local_sr}]"))])
    def test_boot_upg(self, create_vms: list[VM], interrupt_shield: InterruptShield,
                      firmware: str, mode: str, machine: str, package_source: str, local_sr: str) -> None:
        self._test_firstboot(create_vms, interrupt_shield, mode, machine=machine)

    @pytest.mark.usefixtures("xcpng_chained")
    @pytest.mark.parametrize("local_sr", ("nosr", "ext", "lvm"))
    @pytest.mark.parametrize("package_source", ("iso", "net"))
    @pytest.mark.parametrize(("orig_version", "iso_version"), [
        ("90nightly-90nightly", "90nightly"),
        ("83nightly-83nightly", "83nightly"),
        ("830-83nightly", "83nightly"),
        ("821.1-83nightly", "83nightly"),
        ("81-83nightly", "83nightly"),
        ("80-83nightly", "83nightly"),
        ("xs8-83nightly", "83nightly"),
        ("ch821.1-83nightly", "83nightly"),
        ("830net-830net", "830net"), # FIXME
        ("82nightly-82nightly", "82nightly"),
        ("821.1-82nightly", "82nightly"),
        ("821.1-821.1", "821.1"),
    ])
    @pytest.mark.parametrize("firmware", ("uefi", "bios"))
    @pytest.mark.continuation_of.with_args(
        lambda firmware, orig_version, local_sr, package_source: [dict(
            vm="vm1",
            image_test=f"TestNested::test_boot_upg[{firmware}-{orig_version}-host1-{package_source}-{local_sr}]")])
    @pytest.mark.answerfile(
        lambda system_disks_names: AnswerFile("RESTORE").top_append(
            {"TAG": "backup-disk",
             "CONTENTS": system_disks_names[0]},
        ))
    def test_restore(self, vm_booted_with_installer: InstallerVM, system_disks_names: list[str],
                     firmware: str, orig_version: str, iso_version: str, package_source: str, local_sr: str) -> None:
        installer.monitor_restore(vm_booted_with_installer)

    @pytest.mark.usefixtures("xcpng_chained")
    @pytest.mark.parametrize("local_sr", ("nosr", "ext", "lvm"))
    @pytest.mark.parametrize("package_source", ("iso", "net"))
    @pytest.mark.parametrize("mode", (
        "90nightly-90nightly-90nightly",
        "83nightly-83nightly-83nightly",
        "830-83nightly-83nightly",
        "821.1-83nightly-83nightly",
        "81-83nightly-83nightly",
        "80-83nightly-83nightly",
        "xs8-83nightly-83nightly",
        "ch821.1-83nightly-83nightly",
        "830net-830net-830net", # FIXME
        "82nightly-82nightly-82nightly",
        "821.1-82nightly-82nightly",
        "821.1-821.1-821.1",
    ))
    @pytest.mark.parametrize("firmware", ("uefi", "bios"))
    @pytest.mark.continuation_of.with_args(
        lambda firmware, mode, package_source, local_sr: [dict(
            vm="vm1",
            image_test=(f"TestNested::test_restore[{firmware}-{mode}-{package_source}-{local_sr}]"))])
    def test_boot_rst(self, create_vms: list[VM], interrupt_shield: InterruptShield,
                      firmware: str, mode: str, package_source: str, local_sr: str) -> None:
        self._test_firstboot(create_vms, interrupt_shield, mode, is_restore=True)
