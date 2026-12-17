from __future__ import annotations

import pytest

import logging
import re
from enum import StrEnum
from textwrap import dedent

from lib.common import InterruptShield, safe_split
from lib.host import Host

# Requirements:
# From --hosts parameter:
# - host(A1): an XCP-ng host

# no need to be real NTP servers
TEST_NTP_SERVERS = ['127.0.0.1', '127.0.0.2']

RE_CHRONY_SERVERS = re.compile(r"server ([^ ]+)( iburst)?")
RE_XENSOURCE = re.compile(r".* factory-ntp-servers = \[ (.*) \] .*")
XCPNG_NTP_CONF_FILE = '/etc/xapi.conf.d/xcpng-ntp.conf'
RE_XCPNG_NTP_CONF = re.compile(r"^\s*factory-ntp-servers\s*=\s*(.+)\s*$")

class NtpMode(StrEnum):
    DHCP = 'DHCP'
    Custom = 'Custom'
    Factory = 'Factory'
    Disabled = 'Disabled'

class NtpService:
    config: str
    servers: list[str]
    use_dhcp: bool
    service_active: bool

class Chrony(NtpService):
    def __init__(self, host: Host, conf_path: str) -> None:
        # read conf_path and parse it
        self.config = host.ssh(f"cat {conf_path}")
        self.servers = []
        self.use_dhcp = False

        for line in self.config.splitlines():
            m = RE_CHRONY_SERVERS.fullmatch(line)
            if m is not None:
                self.servers.append(m.group(1))
                continue

        # DHCP: check if dhclient script hook is executable
        self.use_dhcp = host.ssh_with_result(
            "test -x /etc/dhcp/dhclient.d/chrony.sh",
        ).returncode == 0

        # check running service
        self.service_active = host.service_started("chronyd.service")

        # workaround: we are starting the service too many time and hit systemd start-limit
        host.ssh("systemctl reset-failed chronyd.service")


def host_ntp_mode(host: Host, value: NtpMode | None = None) -> NtpMode:
    old = host.param_get('ntp-mode')

    # safebed for ntp-mode=Custom: ensure ntp-custom-servers is set when in Custom mode
    # we are fixing it at read-time, in order to properly raise errors at write-time (wrong query)
    if old == NtpMode.Custom and len(host_ntp_custom_servers(host)) == 0:
        # XAPI doesn't allow setting such configuration
        logging.warn(f"Incoherent state for Host.ntp-mode detected (uuid={host.uuid})")
        old = NtpMode.Disabled

    if value is not None and value != old:
        logging.info(f"Setting ntp-mode: {old}->{value}")
        host.param_set('ntp-mode', value)

    return NtpMode(old)

def host_ntp_custom_servers(host: Host, values: list[str] | None = None) -> list[str]:
    old = safe_split(host.param_get('ntp-custom-servers'), sep=', ')

    if values is not None and values != old:
        logging.info(f"Setting ntp-custom-servers: {old}->{values}")
        host.param_set('ntp-custom-servers', ','.join(values))

    return old

def host_xapi_factory_ntp_servers(host: Host) -> list[str]:
    xensource_log = set()

    # use journalctl (XCP-ng >= 9.0)
    xensource_log.update(host.ssh(
        "journalctl --boot --unit=xapi --priority=debug --grep=' factory-ntp-servers = '",
        check=False,
    ).splitlines())

    # use /var/log/xensource.log (XCP-ng < 9.0)
    xensource_log.update(host.ssh(
        "grep -F ' factory-ntp-servers = ' /var/log/xensource.log",
        check=False,
    ).splitlines())

    # extract values from xensource_log
    servers = set()
    for line in xensource_log:
        m = RE_XENSOURCE.match(line)
        if m is not None:
            servers.update(m.group(1).split("; "))

    if len(servers) == 0:
        logging.info(f"No factory default found in logs, Look up for factory-ntp-servers in {XCPNG_NTP_CONF_FILE}")
        line = host.ssh(f"grep -m 1 '^[[:space:]]*factory-ntp-servers[[:space:]]*=' {XCPNG_NTP_CONF_FILE}", check=False)
        m = RE_XCPNG_NTP_CONF.match(line)
        if m is not None:
            servers = set(m.group(1).split())
    assert servers, f"factory-ntp-servers not found in logs nor in {XCPNG_NTP_CONF_FILE}"
    logging.info(f"Using servers {servers}")
    return list(servers)

def host_ntpconf(host: Host) -> NtpService:
    # support only chrony
    return Chrony(host, "/etc/chrony.conf")

@pytest.mark.no_vm
class TestNtpMode:

    def test_idempotence(self, host: Host, interrupt_shield: InterruptShield) -> None:
        """
        Test that mode -> newmode -> mode is idempotent
        """
        with interrupt_shield() as defer:
            initial_mode = host_ntp_mode(host)
            defer(lambda: host_ntp_mode(host, initial_mode))

        with interrupt_shield() as defer:
            previous_servers = host_ntp_custom_servers(host, TEST_NTP_SERVERS)
            defer(lambda: host_ntp_custom_servers(host, previous_servers))

        for mode1 in NtpMode:
            for mode2 in NtpMode:
                if mode1 == mode2:
                    continue

                logging.info(f"Checking {mode1} -> {mode2} -> {mode1}")
                host_ntp_mode(host, mode1)
                configA = host_ntpconf(host).config
                host_ntp_mode(host, mode2)
                host_ntp_mode(host, mode1)
                configB = host_ntpconf(host).config

                if configA != configB:
                    pytest.fail(f"idempotence failed in {mode1} -> {mode2} -> {mode1}")

    def test_factory(self, host: Host, interrupt_shield: InterruptShield) -> None:
        """
        Test for ntp-mode=Factory
        """
        with interrupt_shield() as defer:
            previous = host_ntp_mode(host, NtpMode.Factory)
            defer(lambda: host_ntp_mode(host, previous))

        factory_defaults = host_xapi_factory_ntp_servers(host)
        logging.debug(f"Default factory servers: {factory_defaults}")

        ntpconf = host_ntpconf(host)

        if not ntpconf.service_active:
            pytest.fail("ntp service is not running")

        if ntpconf.use_dhcp:
            pytest.fail("ntp configuration has DHCP enabled whereas in Factory mode")

        if ntpconf.servers == []:
            pytest.fail("ntp configuration has no servers configured")

        for server in ntpconf.servers:
            if server not in factory_defaults:
                pytest.fail("configured ntp servers aren't the factory ones")

    def test_dhcp(self, host: Host, interrupt_shield: InterruptShield) -> None:
        """
        Test for ntp-mode=DHCP
        """
        with interrupt_shield() as defer:
            previous = host_ntp_mode(host, NtpMode.DHCP)
            defer(lambda: host_ntp_mode(host, previous))

        ntpconf = host_ntpconf(host)

        if not ntpconf.service_active:
            pytest.fail("ntp service is not running")

        if not ntpconf.use_dhcp and host.management_pif().ip_configuration_mode() == 'DHCP':
            pytest.fail("ntp configuration has no DHCP enabled ntp servers")

        if ntpconf.servers != []:
            pytest.fail("ntp configuration has static servers configured")

    @pytest.mark.reboot
    def test_dhcp_with_reset(self, host: Host, interrupt_shield: InterruptShield) -> None:
        """
        Test for ntp-mode=DHCP
        The host will be first rebooted to use DHCP (or the test will be skipped if it is already in DHCP).
        The test is done offline and result read once the host rebooted again in its previous network configuration.
        """
        mgmt_pif = host.management_pif()

        mode = mgmt_pif.ip_configuration_mode()
        device = mgmt_pif.device()
        vlan = mgmt_pif.vlan()

        cmd_restore = [
            "/opt/xensource/bin/xe-reset-networking",
            f"--mode={mode}",
            f"--device={device}",
            "--novlan" if vlan is None else f"--vlan={vlan}",
        ]
        if mode == 'Static':
            for name in ['IP', 'netmask', 'gateway', 'DNS']:
                value = mgmt_pif.param_get(name)
                if value:
                    cmd_restore.append(f"--{name.lower()}={value}")

        elif mode == 'DHCP':
            pytest.skip("Skipping as already in mode=DHCP")

        else:
            pytest.fail(f"unsupported IP-configuration-mode: {mode}")

        # set ntp-mode=DHCP now
        with interrupt_shield() as defer:
            previous = host_ntp_mode(host, NtpMode.DHCP)
            defer(lambda: host_ntp_mode(host, previous))

        # install a self-disabling systemd oneshot unit
        with interrupt_shield() as defer:
            host.create_file(
                "/root/run-once.service",
                dedent("""
                    [Unit]
                    Description=Run a command once on next boot
                    After=xapi-init-complete.target
                    Wants=xapi-init-complete.target
                    ConditionPathExists=/root/run-once.sh

                    [Service]
                    Type=oneshot
                    ExecStart=/bin/bash /root/run-once.sh

                    [Install]
                    WantedBy=multi-user.target
                """),
            )
            defer(lambda: host.ssh("rm -f /root/run-once.service"))

        # install script which will be run by the unit
        with interrupt_shield() as defer:
            host.create_file(
                "/root/run-once.sh",
                dedent(f"""
                    #!/bin/bash
                    PATH=/opt/xensource/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin

                    >/root/run-once.log

                    # check hook filemode
                    if [ -x /etc/dhcp/dhclient.d/chrony.sh ]; then
                        echo "HOOK=yes" >>/root/run-once.log
                    else
                        echo "HOOK=no" >>/root/run-once.log
                    fi

                    # reset to previous ntp-mode before rebooting
                    xe host-param-set uuid={host.uuid} ntp-mode={previous}

                    # restore (and reboot)
                    mv -f /root/run-once.sh /root/run-once.sh.old
                    echo yes | {' '.join(cmd_restore)}
                """.strip()),
            )
            defer(lambda: host.ssh("rm -f /root/run-once.sh /root/run-once.sh.old /root/run-once.log"))

        # enable the unit
        with interrupt_shield() as defer:
            host.ssh("systemctl enable /root/run-once.service")
            defer(lambda: host.ssh("systemctl disable /root/run-once.service"))

        # remove log file (to ensure that the one we will read is from this run)
        host.ssh("rm -f /root/run-once.log")

        # host will:
        # - reboot with ntp-mode=DHCP (and alternate IP)
        # - run `run-once.service` unit
        # - reboot with ntp-mode={previous} and get back at the previous IP
        cmd_reset_to_dhcp = [
            "/opt/xensource/bin/xe-reset-networking",
            "--mode=DHCP",
            f"--device={device}",
            "--novlan" if vlan is None else f"--vlan={vlan}",
        ]
        host.ssh(f"( sleep 1 ; echo yes | {' '.join(cmd_reset_to_dhcp)} ) &")

        host.wait_for_host_down()
        host.wait_for_host_up()
        host.wait_for_ssh_reachable()
        host.wait_for_xapi_enabled()

        # check for results
        output = host.ssh("cat /root/run-once.log")
        if output != "HOOK=yes":
            pytest.fail("ntp configuration has no DHCP enabled ntp servers")

    def test_custom(self, host: Host, interrupt_shield: InterruptShield) -> None:
        """
        Test for ntp-mode=Custom
        """
        with interrupt_shield() as defer:
            previous_servers = host_ntp_custom_servers(host, TEST_NTP_SERVERS)
            defer(lambda: host_ntp_custom_servers(host, previous_servers))

        with interrupt_shield() as defer:
            previous = host_ntp_mode(host, NtpMode.Custom)
            defer(lambda: host_ntp_mode(host, previous))

        ntpconf = host_ntpconf(host)

        if not ntpconf.service_active:
            pytest.fail("ntp service is not running")

        if ntpconf.use_dhcp:
            pytest.fail("ntp configuration has DHCP enabled whereas in Custom mode")

        custom_servers = set(host_ntp_custom_servers(host))
        servers = set(ntpconf.servers)
        if servers != custom_servers:
            pytest.fail("ntp servers aren't the custom ones")

    def test_disabled(self, host: Host, interrupt_shield: InterruptShield) -> None:
        """
        Test for ntp-mode=Disabled
        """
        with interrupt_shield() as defer:
            previous = host_ntp_mode(host, NtpMode.Disabled)
            defer(lambda: host_ntp_mode(host, previous))

        ntpconf = host_ntpconf(host)

        if ntpconf.service_active:
            pytest.fail("ntp service is not stopped")
