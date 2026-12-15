from __future__ import annotations

import logging
import os
import re
import shlex
import socket
import subprocess
import tempfile
import uuid
from dataclasses import dataclass

from packaging import version

import lib.commands as commands
from lib.bond import Bond
from lib.common import (
    XeParams,
    _param_add,
    _param_clear,
    _param_get,
    _param_remove,
    _param_set,
    prefix_object_name,
    safe_split,
    strip_suffix,
    strtobool,
    to_xapi_bool,
    wait_for,
    wait_for_not,
)
from lib.netutil import wrap_ip
from lib.network import Network
from lib.pif import PIF
from lib.sr import SR
from lib.tunnel import Tunnel
from lib.vdi import VDI
from lib.vlan import VLAN
from lib.vm import VM
from lib.xo import xo_server_add, xo_server_remove, xo_servers

from typing import TYPE_CHECKING, Literal, overload

if TYPE_CHECKING:
    from lib.pool import Pool

XAPI_CONF_FILE = '/etc/xapi.conf'
XAPI_CONF_DIR = '/etc/xapi.conf.d'

CACHED_VM_UUID_KEY = "xcpng_tests.cached_vm_uuid"

# Start of the lines with which xe reports the parameters a command ignored,
# when given report-ignored-params=warn.
IGNORED_PARAMETER_PREFIX = 'Ignored parameter: '


def host_data(hostname_or_ip: str) -> dict[str, str]:
    # read from data.py
    from data import HOST_DEFAULT_PASSWORD, HOST_DEFAULT_USER, HOSTS
    if hostname_or_ip in HOSTS:
        h_data = HOSTS[hostname_or_ip]
        return h_data
    else:
        return {'user': HOST_DEFAULT_USER, 'password': HOST_DEFAULT_PASSWORD}

def log_xapi_state(hostname_or_ip: str) -> None:
    """
    Log why XAPI isn't ready on a host, after waiting for it failed.

    Nested hosts are destroyed at teardown, with their logs. Best effort: sshd stays up while XAPI is
    down, even in SSH auto mode, but not while XAPI is up and unreachable, so a failure to connect is
    only logged and the caller's error stays the one reported.
    """
    try:
        result = commands.ssh(
            hostname_or_ip,
            'systemctl --no-pager --failed; '
            'systemctl --no-pager --lines=20 status xapi; '
            'tail -n 50 /var/log/xensource.log',
            check=False, simple_output=False,
        )
    except commands.SSHCommandFailed as e:
        logging.warning("Can't get the XAPI state on %s: %s", hostname_or_ip, e.ssherr.strip() or e)
        return
    logging.warning("XAPI state on %s (exit code %d):\n%s%s",
                    hostname_or_ip, result.returncode, result.stdout, result.ssherr)

class Host:
    xe_prefix = "host"
    pool: Pool
    package_manager: str

    # Data extraction is automatic, no conversion from str is done.
    @dataclass
    class BlockDeviceInfo:
        name: str       # short kernel name: "sda", "md0", "dm-3"
        path: str       # full device path: "/dev/sda", "/dev/md/myarray", "/dev/mapper/mpathb"
        size: int       # bytes
        log_sec: int    # logical sector size
        type: str       # "disk", "md", "mpath"
        available: bool # not mounted, not member of md/lvm/mpath/zfs
        wwn: str = ''   # LUN WWN (hex, no 0x prefix); same LUN has same WWN across hosts

    block_devices_info: list[BlockDeviceInfo]

    def __init__(self, pool: Pool, hostname_or_ip: str):
        self.pool = pool
        self.hostname_or_ip = hostname_or_ip
        self.xo_srv_id: str | None = None

        h_data = host_data(self.hostname_or_ip)
        self.user = h_data['user']
        self.password = h_data['password']
        self.skip_xo_config = h_data.get('skip_xo_config', False)

        # SSH to a host that is down hangs for minutes instead of failing.
        if not Host.ssh_reachable(hostname_or_ip):
            raise Exception(f"Host {hostname_or_ip} is unreachable: is it powered on?")

        self.saved_packages_list: list[str] | None = None
        self.saved_rollback_id: int | None = None
        self.inventory = self._get_xensource_inventory()
        self._bios_vendor: str | None = None
        self._can_report_ignored_params: bool | None = None
        self.uuid = self.inventory['INSTALLATION_UUID']
        self.xcp_version = version.parse(self.inventory['PRODUCT_VERSION'])
        self.xcp_version_short = f"{self.xcp_version.major}.{self.xcp_version.minor}"
        self._dom0: VM | None = None

        self.rescan_block_devices_info()

        if self.file_exists('/usr/bin/dnf'):
            self.package_manager = 'dnf'
        elif self.file_exists('/usr/bin/yum'):
            self.package_manager = 'yum'
        else:
            raise Exception("No yum or dnf on the host")

    def __str__(self) -> str:
        return self.hostname_or_ip

    def __repr__(self) -> str:
        return f"Host('{self.hostname_or_ip}')"

    def name(self) -> str:
        return self.param_get('name-label')

    @overload
    def ssh(self, cmd: str, *, check: bool = ..., simple_output: Literal[True] = ...,
            suppress_fingerprint_warnings: bool = ..., background: Literal[False] = ...,
            decode: Literal[True] = ..., multiplexing: bool = ...) -> str:
        ...

    @overload
    def ssh(self, cmd: str, *, check: bool = ..., simple_output: Literal[True] = ...,
            suppress_fingerprint_warnings: bool = ..., background: Literal[False] = ...,
            decode: Literal[False], multiplexing: bool = ...) -> bytes:
        ...

    @overload
    def ssh(self, cmd: str, *, check: bool = ..., simple_output: Literal[False],
            suppress_fingerprint_warnings: bool = ..., background: Literal[False] = ...,
            decode: Literal[True] = ..., multiplexing: bool = ...) -> commands.SSHResult[str]:
        ...

    @overload
    def ssh(self, cmd: str, *, check: bool = ..., simple_output: Literal[False],
            suppress_fingerprint_warnings: bool = ..., background: Literal[False] = ...,
            decode: Literal[False], multiplexing: bool = ...) -> commands.SSHResult[bytes]:
        ...

    @overload
    def ssh(self, cmd: str, *, check: bool = ..., simple_output: bool = ...,
            suppress_fingerprint_warnings: bool = ..., background: Literal[True],
            decode: bool = ..., multiplexing: bool = ...) -> None:
        ...

    @overload
    def ssh(self, cmd: str, *, check: bool = ..., simple_output: bool = ...,
            suppress_fingerprint_warnings: bool = ..., background: Literal[False] = ...,
            decode: Literal[True] = ..., multiplexing: bool = ...) -> str | commands.SSHResult[str]:
        ...

    def ssh(self, cmd: str, *, check: bool = True, simple_output: bool = True,
            suppress_fingerprint_warnings: bool = True, background: bool = False, decode: bool = True,
            multiplexing: bool = True) -> str | bytes | commands.SSHResult[str] | commands.SSHResult[bytes] | None:
        return commands.ssh(self.hostname_or_ip, cmd, check=check, simple_output=simple_output,
                            suppress_fingerprint_warnings=suppress_fingerprint_warnings,
                            background=background, decode=decode, multiplexing=multiplexing)

    def ssh_with_result(self, cmd: str) -> commands.SSHResult[str]:
        # doesn't raise if the command's return is nonzero, unless there's a SSH error
        return commands.ssh_with_result(self.hostname_or_ip, cmd)

    def scp(self, src: str, dest: str, check: bool = True, suppress_fingerprint_warnings: bool = True,
            local_dest: bool = False) -> subprocess.CompletedProcess[bytes]:
        return commands.scp(
            self.hostname_or_ip, src, dest, check=check,
            suppress_fingerprint_warnings=suppress_fingerprint_warnings, local_dest=local_dest
        )

    @property
    def can_report_ignored_params(self) -> bool:
        """Whether xe can report the command-line parameters a command ignored.

        This is the report-ignored-params option of xe, which xe's help
        mentions when xapi supports it. `xe help`, unlike `xe --help`, is
        answered by xapi on the host, not by the xe client, so this checks
        what the server supports.

        Computed on first use rather than in __init__, because xapi may not be
        ready yet when the Host object is created (see Pool.__init__).
        """
        if self._can_report_ignored_params is None:
            self._can_report_ignored_params = 'report-ignored-params' in self.ssh('xe help')
        return self._can_report_ignored_params

    @overload
    def xe(self, action: str, args: XeParams = ..., *, check: bool = ...,
           simple_output: Literal[True] = ..., minimal: bool = ..., force: bool = ...) -> str:
        ...

    @overload
    def xe(self, action: str, args: XeParams = ..., *, check: bool = ...,
           simple_output: Literal[False], minimal: bool = ..., force: bool = ...) -> commands.SSHResult[str]:
        ...

    def xe(self, action: str, args: XeParams = {}, *, check: bool = True,
           simple_output: bool = True, minimal: bool = False, force: bool = False) \
            -> str | commands.SSHResult[str]:
        maybe_param_minimal = ' --minimal' if minimal else ''
        maybe_param_force = ' --force' if force else ''

        def stringify(key: str, value: str | bool | dict[str, str]) -> str:
            if isinstance(value, bool):
                return f"{key}={to_xapi_bool(value)}"
            if isinstance(value, dict):
                ret = ""
                for key2, value2 in value.items():
                    ret += f'{key}:{key2}={shlex.quote(value2)} '
                return ret.rstrip()
            return f'{key}={shlex.quote(value)}'

        command: str = f'xe {action}{maybe_param_minimal}{maybe_param_force} ' + \
            ' '.join(stringify(key, value) for key, value in args.items())
        if not self.can_report_ignored_params:
            if simple_output:
                return self.ssh(command, check=check, simple_output=True)
            else:
                return self.ssh(command, check=check, simple_output=False)

        # xe reports the ignored parameters on stderr, which ssh mixes into
        # the output: take the report lines out of it, so that callers get
        # the same output as without the report.
        command += ' report-ignored-params=warn'
        result = self.ssh(command, check=False, simple_output=False)
        lines = result.stdout.splitlines(keepends=True)
        ignored = [line[len(IGNORED_PARAMETER_PREFIX):].strip()
                   for line in lines if line.startswith(IGNORED_PARAMETER_PREFIX)]
        output = ''.join(line for line in lines if not line.startswith(IGNORED_PARAMETER_PREFIX))

        # A failed command may not have got as far as reading some of its
        # parameters, so the report only counts for successful ones.
        if result.returncode != 0:
            if check:
                raise commands.SSHCommandFailed(result.returncode, output.strip(), command,
                                                ssherr=result.ssherr)
        elif ignored:
            logging.warning("xe ignored parameter(s) %s in: %s", ", ".join(ignored), command)

        if simple_output:
            return output.strip()
        else:
            return commands.SSHResult[str](result.returncode, output, ssherr=result.ssherr)

    @overload
    def param_get(self, param_name: str, key: str | None = ...,
                  accept_unknown_key: Literal[False] = ...) -> str:
        ...

    @overload
    def param_get(self, param_name: str, key: str | None = ...,
                  accept_unknown_key: Literal[True] = ...) -> str | None:
        ...

    def param_get(self, param_name: str, key: str | None = None, accept_unknown_key: bool = False) -> str | None:
        return _param_get(self, self.xe_prefix, self.uuid,
                          param_name, key, accept_unknown_key)

    def param_set(self, param_name: str, value: str | bool | dict[str, str], key: str | None = None) -> None:
        _param_set(self, self.xe_prefix, self.uuid,
                   param_name, value, key)

    def param_remove(self, param_name: str, key: str, accept_unknown_key: bool = False) -> None:
        _param_remove(self, self.xe_prefix, self.uuid,
                      param_name, key, accept_unknown_key)

    def param_add(self, param_name: str, value: str, key: str | None = None) -> None:
        _param_add(self, self.xe_prefix, self.uuid,
                   param_name, value, key)

    def param_clear(self, param_name: str) -> None:
        _param_clear(self, self.xe_prefix, self.uuid,
                     param_name)

    def create_file(self, filename: str, text: str) -> None:
        with tempfile.NamedTemporaryFile('w') as file:
            file.write(text)
            file.flush()
            self.scp(file.name, filename)

    def add_xcpng_repo(self, name: str, base_repo: str = 'xcp-ng') -> None:
        assert base_repo in ['xcp-ng', 'vates']
        base_repo_url = 'http://mirrors.xcp-ng.org/' if base_repo == 'xcp-ng' else 'https://repo.vates.tech/xcp-ng/'
        major = self.xcp_version.major
        version = self.xcp_version_short
        self.create_file(f"/etc/yum.repos.d/xcp-ng-{name}.repo", (
            f"[xcp-ng-{name}]\n"
            f"name=XCP-ng {name} Repository\n"
            f"baseurl={base_repo_url}/{major}/{version}/{name}/x86_64/\n"
            "enabled=1\n"
            "gpgcheck=1\n"
            "repo_gpgcheck=1\n"
            "gpgkey=file:///etc/pki/rpm-gpg/RPM-GPG-KEY-xcpng\n"
        ))

    def remove_xcpng_repo(self, name: str) -> None:
        self.ssh(f'rm -f /etc/yum.repos.d/xcp-ng-{name}.repo')

    @overload
    def execute_script(self, script_contents: str, *, shebang: str = ..., simple_output: Literal[True] = ...) -> str:
        ...

    @overload
    def execute_script(
        self, script_contents: str, *, shebang: str = ..., simple_output: Literal[False]
    ) -> commands.SSHResult[str]:
        ...

    def execute_script(self, script_contents: str, shebang: str = 'sh',
                       simple_output: bool = True) -> str | commands.SSHResult[str]:
        with tempfile.NamedTemporaryFile('w') as script:
            os.chmod(script.name, 0o775)
            script.write('#!/usr/bin/env ' + shebang + '\n')
            script.write(script_contents)
            script.flush()
            try:
                remote_path = self.ssh("mktemp").strip()
                self.scp(script.name, remote_path)
                self.ssh(f'chmod 0755 {remote_path}')
            except Exception as e:
                logging.error("Failed to create temporary file. %s", e)
                raise

            try:
                logging.debug(f"[{self}] # Will execute this temporary script:\n{script_contents.strip()}")
                return self.ssh(remote_path, simple_output=simple_output)
            finally:
                self.ssh(f'rm -f {remote_path}')

    def _get_xensource_inventory(self) -> dict[str, str]:
        output = self.ssh('cat /etc/xensource-inventory')
        inventory: dict[str, str] = {}
        for line in output.splitlines():
            key, raw_value = line.split('=')
            inventory[key] = raw_value.strip('\'')
        return inventory

    def _get_bios_vendor(self) -> str:
        """Get Bios Vendor information for Host.

        Performs a dmidecode command to get this bios information::

            dmidecode -s bios-vendor

        >>> my_host._get_bios_vendor()
        Xen
        """
        return self.ssh('dmidecode -s bios-vendor')

    @property
    def is_nested(self) -> bool:
        """The host is nested or not (physical).
        """
        if self._bios_vendor is None:
            self._bios_vendor = self._get_bios_vendor()
        return 'Xen' in self._bios_vendor

    def xo_get_server_id(self) -> str | None:
        if self.xo_srv_id is None:
            servers = xo_servers(host=wrap_ip(self.hostname_or_ip))

            if len(servers) == 0:
                return None

            self.xo_srv_id = servers[0].id

        return self.xo_srv_id

    def xo_server_remove(self) -> None:
        server_id = self.xo_get_server_id()
        if server_id is not None:
            xo_server_remove(server_id)
            self.xo_srv_id = None

    def xo_server_add(self, username: str, password: str, label: str | None = None) -> None:
        """Add this host to XO and set `self.xo_srv_id` property."""
        self.xo_server_remove()
        self.xo_srv_id = xo_server_add(
            label or f"Auto tests {self.hostname_or_ip}",
            wrap_ip(self.hostname_or_ip),
            username,
            password,
            allowUnauthorized=True,
        )

    def xo_server_connected(self) -> bool:
        servers = xo_servers(host=wrap_ip(self.hostname_or_ip))

        if len(servers) == 0:
            return False

        return servers[0].status == "connected"

    @staticmethod
    def vm_cache_key(uri: str) -> str:
        return f"[Cache for {strip_suffix(uri, '.xva')}]"

    def cached_vm(self, uri: str, sr_uuid: str) -> VM | None:
        assert sr_uuid, "A SR UUID is necessary to use import cache"
        cache_key = self.vm_cache_key(uri)
        # Look for an existing cached VM
        vm_uuids = safe_split(self.xe('vm-list', {'name-description': cache_key}, minimal=True), ',')

        for vm_uuid in vm_uuids:
            vm = VM(vm_uuid, self)
            vm_cached_uuid = vm.param_get('other-config', key=CACHED_VM_UUID_KEY, accept_unknown_key=True)
            if vm_uuid != vm_cached_uuid:
                continue
            # Make sure the VM is on the wanted SR.
            # Assumption: if the first disk is on the SR, the VM is.
            # If there's no VDI at all, then it is virtually on any SR.
            if not vm.vdi_uuids() or vm.get_sr().uuid == sr_uuid:
                logging.info(f"[{self}] Reusing cached VM {vm.uuid} for {uri}")
                return vm
        logging.info(f"[{self}] Could not find a VM in cache for {uri!r}")
        return None

    def import_vm(self, uri: str, sr_uuid: str | None = None, use_cache: bool = False) -> VM:
        vm = None

        if uri.startswith("clone://") or uri.startswith("clone+start://"):
            assert sr_uuid is not None
            protocol, filename = uri.split("://", maxsplit=1)
            base_vm = self.cached_vm(filename, sr_uuid)
            if base_vm is None:
                raise RuntimeError(f"VM {filename!r} not in cache (in SR {sr_uuid})")
            vm = base_vm.clone()
            if protocol == "clone+start":
                vm.start()
                wait_for(vm.is_running, f"[{self}] Wait for VM running ({vm.uuid})")
            return vm

        if use_cache:
            assert sr_uuid is not None
            vm = self.cached_vm(uri, sr_uuid)
            if vm:
                return vm

        params: XeParams = {}
        msg = f"[{self}] Import VM {uri}"
        if '://' in uri:
            params['url'] = uri
        else:
            params['filename'] = uri
        if sr_uuid is not None:
            msg += " (SR: %s)" % sr_uuid
            params['sr-uuid'] = sr_uuid
        logging.info(msg)
        vm_uuid = self.xe('vm-import', params)
        vm_name = prefix_object_name(self.xe('vm-param-get', {'uuid': vm_uuid, 'param-name': 'name-label'}))
        vm = VM(vm_uuid, self)
        vm.param_set('name-label', vm_name)
        # Set VM VIF networks to the host's management network
        for vif in vm.vifs():
            vif.move(self.management_network())
        if use_cache:
            cache_key = self.vm_cache_key(uri)
            logging.info(f"[{self}] Marking VM {vm.uuid} as cached")
            vm.param_set('name-description', cache_key)
            vm.param_set('other-config', vm.uuid, key=CACHED_VM_UUID_KEY)
        return vm

    def import_iso(self, uri: str, sr: SR) -> VDI:
        random_name = str(uuid.uuid4())

        vdi_uuid = self.xe(
            "vdi-create",
            {
                "sr-uuid": sr.uuid,
                "name-label": random_name,
                "virtual-size": "0",
            },
        )

        download_path = None
        try:
            params: XeParams = {'uuid': vdi_uuid}
            if '://' in uri:
                logging.info(f"[{self}] Download ISO {uri}")
                download_path = f'/tmp/{vdi_uuid}'
                self.ssh(f"curl -o '{download_path}' '{uri}'")
                params['filename'] = download_path
            else:
                params['filename'] = uri
            logging.info(f"[{self}] Import ISO {uri}: name {random_name}, uuid {vdi_uuid}")

            self.xe('vdi-import', params)
        finally:
            if download_path:
                self.ssh(f"rm -f '{download_path}'")

        return VDI(vdi_uuid, sr=sr)

    def vm_from_template(self, name: str, template: str) -> VM:
        params: XeParams = {
            "new-name-label": prefix_object_name(name),
            "template": template,
            "sr-uuid": self.main_sr_uuid(),
        }
        vm_uuid = self.xe('vm-install', params)
        return VM(vm_uuid, self)

    def pool_has_vm(self, vm_uuid: str, vm_type: str = 'vm') -> bool:
        if vm_type == 'snapshot':
            return self.xe('snapshot-list', {'uuid': vm_uuid}, minimal=True) == vm_uuid
        else:
            return self.xe('vm-list', {'uuid': vm_uuid}, minimal=True) == vm_uuid

    def get_system_uuid(self) -> str:
        """Get system uuid of current host.

        In case host is nested, it uses `system-serial-number` instead of `system-uuid`.

        If command result is empty or None, it raises an Error.

        Performs the following command::

            dmidecode -s [system-uuid|system-serial-number]

        ref: `dmidecode(8) <https://man.archlinux.org/man/dmidecode.8.en#s>__`
        """
        # TODO: This workaround is tracked in XCPNG-2775
        dmi_key = "system-serial-number" if self.is_nested else "system-uuid"
        system_uuid = self.ssh(f"dmidecode -s {dmi_key}").lower().strip()
        if not system_uuid:
            raise ValueError(f"The system uuid '{system_uuid}' is incorrect.")

        return system_uuid

    def yum_clean_metadata(self) -> str:
        """Quietly removes cached metadata on target.

        Performs the following shell command::

            yum clean metadata -q
        """
        logging.info(f"[{self}] Removing cache metadata...")
        return self.ssh(f"{self.package_manager} clean metadata -q --enablerepo='*'")

    def yum_update(self, enablerepos: list[str] = [], disablerepos: list[str] = []) -> str:
        """Updates packages on target.

        Performs the following shell command::

            yum update -y
            # with enablerepos
            yum update -y --enablerepo=extra1 --enablerepos=extra2
            # with disablerepos
            yum update -y --disablerepo=extra1 --disablerepos=extra2

        :param enablerepos: Enable one or more repositories (default: [])
        :param disablerepos: Disable one or more repositories (default: [])
        """
        base_command = f'{self.package_manager} update -y'

        logging.info(f"[{self}] Updating packages...")
        if disablerepos:
            extra = " ".join(f"--disablerepo={r}" for r in disablerepos)
            base_command = f"{base_command} {extra}"
        if enablerepos:
            extra = " ".join(f"--enablerepo={r}" for r in enablerepos)
            base_command = f"{base_command} {extra}"

        return self.ssh(base_command)

    def update(self, enablerepos: list[str] = [], disablerepos: list[str] = [], reboot: bool = True) -> None:
        """Updates current host.

        An helper function that wraps update tasks on current host.

        When reboot is requested, the host is only rebooted if packages were
        actually updated.

        :param list[str] enablerepos:
            Repositories to enable when updating.
        :param list[str] disablerepos:
            Repositories to disable when updating.
        :param bool reboot:
            Choose to reboot or not after update (default: True).
        """
        logging.info(f"[{self}] Updating...")

        self.yum_clean_metadata()
        output = self.yum_update(enablerepos=enablerepos, disablerepos=disablerepos)
        if reboot and "No packages marked for update" not in output:
            # Everything's ok, just reboot
            self.reboot(verify=True)
        elif reboot:
            logging.info(f"[{self}] No packages updated, skipping reboot")

        logging.info(f"[{self}] Updated successfully!")

    def restart_toolstack(self, verify: bool = False) -> None:
        logging.info(f"[{self}] Restart toolstack on host")
        self.ssh('xe-toolstack-restart')
        if verify:
            self.wait_for_xapi_enabled()

    def wait_for_host_down(self, timeout_secs: int = 3 * 60) -> None:
        wait_for_not(
            lambda: commands.local_cmd(["ping", "-c1", self.hostname_or_ip], check=False).returncode == 0,
            f"[{self}] Wait for host down",
            timeout_secs=timeout_secs,
            retry_delay_secs=2,
        )

    def wait_for_host_up(self, timeout_secs: int = 10 * 60) -> None:
        wait_for(
            lambda: commands.local_cmd(["ping", "-c1", self.hostname_or_ip], check=False).returncode == 0,
            f"[{self}] Wait for host up",
            timeout_secs=timeout_secs,
            retry_delay_secs=10,
        )

    def get_free_port(self) -> int:
        """Ask the remote host for a free TCP port by binding to port 0."""
        script = """\
import socket
s = socket.socket()
s.bind(('', 0))
print(s.getsockname()[1])
s.close()
"""
        result = self.execute_script(script, shebang="python3")
        return int(result)

    def is_port_open(self, port: int = 22, timeout: int = 1) -> bool:
        """
        Return True if a TCP connection to the given port on this host succeeds, False otherwise.

        port defaults to 22 (ssh), which is expected to be open on a host.
        """
        try:
            socket.create_connection((self.hostname_or_ip, port), timeout=timeout).close()
            return True
        except OSError:
            return False

    def wait_for_port(self, port: int = 22, timeout_secs: int = 10, retry_delay_secs: int = 1) -> None:
        """
        Poll until the given TCP port on this host is open, or raise TimeoutError.

        port defaults to 22 (ssh), which is expected to be open on a host.
        """
        wait_for(
            lambda: self.is_port_open(port),
            f"[{self}] Wait for port {port} to be open",
            timeout_secs=timeout_secs,
            retry_delay_secs=retry_delay_secs,
        )

    # Static so that an address can be checked without a Host object.
    @staticmethod
    def ssh_reachable(hostname_or_ip: str) -> bool:
        return commands.local_cmd(["nc", "-zw5", hostname_or_ip, "22"], check=False).returncode == 0

    def is_ssh_reachable(self) -> bool:
        return Host.ssh_reachable(self.hostname_or_ip)

    def wait_for_ssh_reachable(self, timeout_secs: int = 10 * 60) -> None:
        wait_for(
            self.is_ssh_reachable,
            f"[{self}] Wait for ssh up on host",
            timeout_secs=timeout_secs,
            retry_delay_secs=5
        )

    def boot_id(self) -> str:
        return self.ssh('cat /proc/sys/kernel/random/boot_id')

    def xapi_pid(self) -> str:
        return self.ssh('pidof -s xapi', check=False)

    def wait_for_xapi_restart(self, old_pid: str, timeout_secs: int = 10 * 60) -> None:
        """Until a new xapi process runs, xapi-wait-init-complete may still answer for the old one."""
        wait_for(
            lambda: self.xapi_pid() not in ('', old_pid),
            f"[{self}] Wait for xapi to restart",
            timeout_secs=timeout_secs,
        )

    def wait_for_xapi_enabled(self, timeout_secs: int = 30 * 60) -> None:
        logging.info(f"[{self}] Wait for XAPI to complete initialization")
        try:
            self.ssh(f"xapi-wait-init-complete {timeout_secs}")
        except commands.SSHCommandFailed:
            log_xapi_state(self.hostname_or_ip)
            raise
        assert self.is_enabled()

    def is_enabled(self) -> bool:
        try:
            return strtobool(self.param_get('enabled'))
        except commands.SSHCommandFailed:
            # If XAPI is not ready yet, or the host is down, this will throw. We return False in that case.
            return False

    def has_updates(self) -> bool:
        try:
            # yum check-update returns 100 if there are updates, 1 if there's an error, 0 if no updates
            self.ssh(f'{self.package_manager} check-update')
            # returned 0, else there would have been a SSHCommandFailed
            return False
        except commands.SSHCommandFailed as e:
            if e.returncode == 100:
                return True
            else:
                raise

    def get_last_yum_history_tid(self) -> int:
        """
        Get the last transaction in yum history.

        The output looks like this (when not polluted by plugin output, hence '--noplugins' below):

        ID     | Command line             | Date and time    | Action(s)      | Altered
        -------------------------------------------------------------------------------
            37 | install -y --enablerepo= | 2021-03-08 15:27 | Install        |    1
            36 | remove ceph-common       | 2021-03-08 15:26 | Erase          |    1
            35 | install -y --enablerepo= | 2021-03-08 15:19 | Install        |    1
            34 | remove -y ceph-common    | 2021-03-08 15:13 | Erase          |    1
        [...]
        """
        try:
            history_str = self.ssh(f'{self.package_manager} history list --noplugins')
        except commands.SSHCommandFailed as e:
            if 'Error: Failed history list' not in e.stdout:
                # this is not the expected error for an empty history list, re-raise the exception
                raise
            # yum history list fails on xcp-ng 8 if the list is empty, but dnf history list works properly on xcp-ng 9.
            # Just use a fake empty value to deal with both versions in the same way.
            if self.package_manager == 'yum':
                history_str = '''ID     | Command line             | Date and time    | Action(s)      | Altered
-------------------------------------------------------------------------------'''
            else:
                raise

        def split_history(history_str: str) -> list[str]:
            history = history_str.splitlines()
            line_index = None
            for i in range(len(history)):
                if history[i].startswith('--------'):
                    line_index = i
                    break
            if line_index is None:
                raise Exception('Unable to get yum transactions')
            return history[line_index + 1:]

        history = split_history(history_str)
        if not history:
            # we need a transaction to already exist. Install a small package with no deps, and remove it immediately.
            logging.info(f"[{self}] Install and remove a small package to workaround empty yum history.")
            self.yum_install(['dummypkg'])
            self.yum_remove(['dummypkg'])
            history = split_history(self.ssh(f'{self.package_manager} history list --noplugins'))

        try:
            return int(history[0].split()[0])
        except ValueError:
            raise Exception('Unable to parse correctly last yum history tid. Output:\n' + history_str)

    def yum_install(self, packages: list[str], enablerepo: str | None = None) -> str:
        logging.info(f"[{self}] Install packages: {' '.join(packages)} on host")
        opts = '--setopt=skip_missing_names_on_install=False' if self.package_manager == 'yum' else ''
        cmd = f'{self.package_manager} install {opts} -y'
        if enablerepo is not None:
            cmd = f'{cmd} --enablerepo={enablerepo}'
        return self.ssh(f'{cmd} {" ".join(packages)}')

    def yum_remove(self, packages: list[str]) -> str:
        logging.info(f"[{self}] Remove packages: {' '.join(packages)} from host")
        return self.ssh(f'{self.package_manager} remove -y {" ".join(packages)}')

    def packages(self) -> list[str]:
        """Returns the list of installed RPMs - with epoch, version, release, arch."""
        return sorted(self.ssh('rpm -qa --qf "%{NAME}-%{EPOCHNUM}:%{VERSION}-%{RELEASE}.%{ARCH}\n"').splitlines())

    def check_packages_available(self, packages: list[str]) -> bool:
        """ Check if a given package list is available in the YUM repositories. """
        return len(self.ssh(f'repoquery {" ".join(packages)}').splitlines()) == len(packages)

    def get_available_package_versions(self, package: str) -> list[str]:
        return self.ssh(f'repoquery --show-duplicates {package}').splitlines()

    def is_package_installed(self, package: str) -> bool:
        return self.ssh_with_result(f'rpm -q {package}').returncode == 0

    def get_installed_package_version(self, package: str) -> str | None:
        res = self.ssh_with_result(f"rpm -q --qf '%{{VERSION}}-%{{RELEASE}}' {package}")
        return res.stdout if res.returncode == 0 else None

    def yum_save_state(self) -> None:
        logging.info(f"[{self}] Save yum state for host")
        # For now, that saved state feature does not support several saved states
        assert self.saved_packages_list is None, "There is already a saved package list set"
        self.saved_packages_list = self.packages()
        self.saved_rollback_id = self.get_last_yum_history_tid()

    def yum_restore_saved_state(self) -> None:
        logging.info(f"[{self}] Restore yum state for host")
        """ Restore yum state to saved state. """
        assert self.saved_packages_list is not None, \
            "Can't restore previous state without a package list: no saved packages list"
        assert self.saved_rollback_id is not None, \
            "Can't restore previous state without a package list: no rollback id"

        assert isinstance(self.saved_rollback_id, int)
        saved_packages_list = self.saved_packages_list
        saved_rollback_id = self.saved_rollback_id
        # Forget the saved state now, even if the rollback fails below: keeping
        # it would only make the next yum_save_state() fail as well.
        self.saved_packages_list = None
        self.saved_rollback_id = None

        repositories = ['xcp-ng-base']
        if self.xcp_version.major == 8:
            # TODO: activate those repositories in xcp-ng 9. For now they are not available.
            repositories += ['xcp-ng-testing', 'xcp-ng-updates']
        # An update may have replaced the package of the running kernel, which
        # yum protects: an empty protected_packages lets the rollback restore it.
        self.ssh(f'{self.package_manager} history rollback --setopt=protected_packages='
                 f' --enablerepo={",".join(repositories)} {saved_rollback_id} -y')
        pkgs = self.packages()
        if saved_packages_list != pkgs:
            missing = [x for x in saved_packages_list if x not in set(pkgs)]
            extra = [x for x in pkgs if x not in set(saved_packages_list) and not x.startswith("gpg-pubkey-")]
            if missing or extra:
                raise Exception(
                    "Yum state badly restored. Missing: [%s], extra: [%s]." % (' '.join(missing), ' '.join(extra))
                )

    def service_started(self, name: str) -> bool:
        return self.ssh(f'systemctl is-active {name}', check=False) == 'active'

    def reboot(self, verify: bool = False) -> None:
        logging.info(f"[{self}] Reboot host")
        # Running `reboot` directly immediately disconnects the ssh session and makes the ssh client return with an
        # error code. Instead, we schedule the reboot a few seconds later to let the ssh command return properly.
        self.ssh('systemd-run --on-active=2s reboot')
        if verify:
            self.wait_for_host_down()
            self.wait_for_host_up()
            self.wait_for_ssh_reachable()
            self.wait_for_xapi_enabled()

    def hard_power_off(self, verify: bool = False) -> None:
        logging.info(f"[{self}] Hard power-off")
        # SysRq 'o' powers off immediately. SSH often fails once the host dies - that is expected.
        try:
            self.ssh('echo 1 > /proc/sys/kernel/sysrq; echo o > /proc/sysrq-trigger')
        except commands.SSHCommandFailed:
            pass
        if verify:
            # Host should die quickly; keep a short timeout unlike reboot's 3 min default.
            self.wait_for_host_down(timeout_secs=30)

    def management_network(self) -> str:
        return self.xe('network-list', {'bridge': self.inventory['MANAGEMENT_INTERFACE']}, minimal=True)

    def management_pif(self) -> PIF:
        uuid = self.xe('pif-list', {'management': True, 'host-uuid': self.uuid}, minimal=True)
        return PIF(uuid, self)

    def disk_by_id_symlinks(self) -> dict[str, list[str]]:
        """
        Extract the `/dev/disk/by-id` symlinks of every device, as a dict of
        {device_name: [list of symlinks], ...}.

        Same approach as the one used by the `lsblk.py` XAPI plugin:
        https://github.com/xcp-ng/xcp-ng-xapi-plugins/blob/d3a89f29eefad5c714c302f24d6ced0934448e66/SOURCES/etc/xapi.d/plugins/lsblk.py

        The differences are:
        - the output of `udevadm info` is filtered on the server, to transfer only the useful
          lines instead of the whole database, which weighs several hundreds of kilobytes
        - devices having no `disk/by-id` symlink are not present in the dict at all, instead of
          being mapped to an empty list
        """
        result: dict[str, list[str]] = {}
        # udev exports each device as a block of `KEY: value` lines: `P:`, `N:` for the device name,
        # then the properties (`E:`) and the symlinks (`S:`). Grep is used to reduce what is
        # transferred over SSH, in three steps:
        # - keep only the name lines and the `disk/by-id` symlinks, ignoring the other symlinks
        #   (`by-label`, `by-path`, ...) and all the properties: the name of a device then sits
        #   right before its own symlinks
        # - keep the line preceding each symlink: only the names having at least one symlink are
        #   kept, and this also prints the other symlinks of the same device once more
        # - filter that output again to drop the duplicated symlinks and the `--` separators that
        #   `grep -B1` inserts between non-contiguous blocks
        udev_export = self.ssh(
            "set -o pipefail; udevadm info --export-db | "
            "grep -E '^(N: |S: disk/by-id/)' | "
            "grep -B1 '^S: disk/by-id/' | "
            "grep -E '^(N: |S: disk/by-id/)'"
        )
        for device in udev_export.split("N: "):
            if not device:
                continue
            name, *symlinks = device.splitlines()
            symlinks = sorted(
                "/dev/" + symlink.removeprefix("S: ")
                for symlink in symlinks
                if symlink.startswith("S: ")
            )
            result[name] = symlinks
        return result

    def rescan_block_devices_info(self) -> None:
        """
        Initialize information about block devices: local disks, mdadm arrays, and multipath devices.

        Despite those being mostly static, it can be necessary to rescan,
        when we test how XCP-ng reacts to changes of hardware (or
        reconfiguration of device blocksize), or after a reboot.

        Handled device scenarios and their effect on `available`:

        - Plain disk, no children: available unless the disk itself has a
          mountpoint.
        - Partitioned disk: available if no partition is mounted and no partition
          has a used child (lvm, md, mpath, crypt); unavailable otherwise.
        - Disk member of an mdadm array: the disk itself is unavailable; the md
          array is added as a separate entry (type 'md'), deduplicated across
          member appearances, and available if it has no mountpoint and no used
          children.
        - LUN with multipath configured: each path appears as a 'disk' entry and
          a shared 'mpath' entry as its child. The path disks are unavailable
          (mpath child); the mpath device is added once (type 'mpath'),
          deduplicated by kname across path appearances.
        - LUN accessible through multiple paths without multipath configured:
          multiple 'disk' entries with no children but sharing the same WWN.
          Deduplicated to a single entry (first path seen) based on WWN.
        """
        RAID_TYPES = {'raid0', 'raid1', 'raid4', 'raid5', 'raid6', 'raid10', 'linear'}
        USED_TYPES = RAID_TYPES | {'lvm', 'mpath', 'crypt'}
        LSBLK_FIELDS = 'NAME,KNAME,PKNAME,SIZE,LOG-SEC,TYPE,MOUNTPOINT,WWN'
        # The device major numbers we have on an xcp-ng host, except 254 (tapdev) and 202 (xvd)
        # From /dev/devices:
        #   8 sd
        #   9 md
        #  65 sd
        #  66 sd
        #  67 sd
        #  68 sd
        #  69 sd
        #  70 sd
        #  71 sd
        # 128 sd
        # 129 sd
        # 130 sd
        # 131 sd
        # 132 sd
        # 133 sd
        # 134 sd
        # 135 sd
        # 252 mdp
        # 253 device-mapper
        # 259 blkext
        LSBLK_MAJOR_NUMBERS = '8,9,65,66,67,68,69,70,71,128,129,130,131,132,133,134,135,252,253,259'

        devices: list[Host.BlockDeviceInfo] = []

        raw = self.ssh(f'lsblk --pairs --bytes --output {LSBLK_FIELDS} --include {LSBLK_MAJOR_NUMBERS}')
        by_id_symlinks = self.disk_by_id_symlinks()

        def _split_keys(line: str) -> list[tuple[str, str]]:
            return re.findall(r'(\S+)=(".*?"|\S+)', line)

        # Only parse the device lines: stderr is mixed with stdout, and lsblk < 2.28 warns there about each
        # /sys/block entry whose device number it can't read, even of a major we exclude: a hidden NVMe
        # multipath device, or a device that vanishes during the scan, such as the tapdev of a tapdisk
        # being destroyed ("lsblk: tdb: unknown device name")
        rows = [
            {key.lower(): val.strip('"') for key, val in _split_keys(line)}
            for line in raw.strip().splitlines()
            if line.startswith('NAME=')
        ]

        # build children map: kname -> list of child knames
        children: dict[str, list[str]] = {}
        for r in rows:
            if r['pkname']:
                children.setdefault(r['pkname'], []).append(r['kname'])

        # availability from lsblk fields: no mountpoint, not a "used" type, all descendants also free
        def _row_by_kname(kname: str) -> dict[str, str] | None:
            for r in rows:
                if r['kname'] == kname:
                    return r
            return None

        def _all_available(kname: str) -> bool:
            r = _row_by_kname(kname)
            if r is None:
                return False
            if r['mountpoint'] or r['type'] in USED_TYPES:
                return False
            return all(_all_available(c) for c in children.get(kname, []))

        seen_knames: set[str] = set()
        seen_wwns: set[str] = set()

        for r in rows:
            # A device that is still appearing, such as an iSCSI LUN while an SR probe logs in to its target, can be
            # listed before its size and sector size are known. It can't be used yet: skip it.
            if not r['size'] or not r['log-sec']:
                logging.debug(f"[{self}] Skipping block device {r['name']}: its size or sector size is unknown")
                continue

            # --- local disks ---
            if r['type'] == 'disk' and not r['pkname']:
                wwn = r['wwn']
                if wwn:
                    if wwn in seen_wwns:
                        continue
                    seen_wwns.add(wwn)
                symlinks = by_id_symlinks.get(r['name'], [])
                if symlinks:
                    path, *_ = symlinks
                else:
                    # Fallback to `/dev/{name}` if no symlinks have been reported
                    path = f'/dev/{r["name"]}'
                    logging.warning(f"No symlinks were reported for {path} on {self.hostname_or_ip}")
                devices.append(Host.BlockDeviceInfo(
                    name=r['name'],
                    path=path,
                    size=int(r['size']),
                    log_sec=int(r['log-sec']),
                    type='disk',
                    available=_all_available(r['kname']),
                    wwn=wwn.removeprefix('0x'),
                ))

            # --- mdadm arrays (may appear once per member, deduplicate) ---
            elif r['type'] in RAID_TYPES:
                if r['kname'] in seen_knames:
                    continue
                seen_knames.add(r['kname'])
                available = not r['mountpoint'] and all(_all_available(c) for c in children.get(r['kname'], []))
                devices.append(Host.BlockDeviceInfo(
                    name=r['name'],
                    path=f'/dev/{r["name"]}',
                    size=int(r['size']),
                    log_sec=int(r['log-sec']),
                    type='md',
                    available=available,
                ))

            # --- multipath devices (may appear once per path, deduplicate) ---
            elif r['type'] == 'mpath':
                if r['kname'] in seen_knames:
                    continue
                seen_knames.add(r['kname'])
                available = not r['mountpoint'] and all(_all_available(c) for c in children.get(r['kname'], []))
                wwn = r['name'][1:17] if re.fullmatch(r'3[0-9a-f]{32}', r['name']) else ''
                devices.append(Host.BlockDeviceInfo(
                    name=r['kname'],
                    path=f'/dev/mapper/{r["name"]}',
                    size=int(r['size']),
                    log_sec=int(r['log-sec']),
                    type='mpath',
                    available=available,
                    wwn=wwn,
                ))

        self.block_devices_info = sorted(devices, key=lambda d: d.size, reverse=True)
        logging.debug(f"[{self}] blockdevs found: {[d.name for d in self.block_devices_info]}")

    def disks(self) -> list[Host.BlockDeviceInfo]:
        """ List of all block devices (local disks, mdadm arrays, multipath devices). """
        return list(self.block_devices_info)

    def file_exists(self, filepath: str, regular_file: bool = True) -> bool:
        option = '-f' if regular_file else '-e'
        return self.ssh_with_result(f'test {option} {filepath}').returncode == 0

    def binary_exists(self, binary: str) -> bool:
        return self.ssh_with_result(f'which {binary}').returncode == 0

    def is_symlink(self, filepath: str) -> bool:
        return self.ssh_with_result(f'test -L {filepath}').returncode == 0

    def sha256sum(self, filepath: str | os.PathLike[str]) -> str:
        return self.ssh(f'sha256sum {filepath}').split()[0]

    def sr_create(self, sr_type: str, label: str, device_config: dict[str, str], shared: bool = False,
                  verify: bool = False) -> SR:
        params: XeParams = {
            'host-uuid': self.uuid,
            'type': sr_type,
            'name-label': prefix_object_name(label),
            'content-type': 'iso' if sr_type == 'iso' else 'user',
            'shared': shared
        }
        for key, value in device_config.items():
            params['device-config:{}'.format(key)] = value

        logging.info(
            f"[{self}] Create {sr_type} SR on host with label '{label}' and device-config: {str(device_config)}"
        )
        sr_uuid = self.xe('sr-create', params)
        sr = SR(sr_uuid, self.pool)
        if verify:
            wait_for(sr.exists, f"[{self}] Wait for SR {sr_uuid} to exist")
        return sr

    def is_master(self) -> bool:
        return self.ssh('cat /etc/xensource/pool.conf') == 'master'

    def local_vm_srs(self) -> list[SR]:
        sr_uuids = safe_split(self.xe('pbd-list', {'host-uuid': self.uuid, 'params': 'sr-uuid'}, minimal=True))
        srs = [SR(sr_uuid, self.pool) for sr_uuid in sr_uuids]
        return SR.for_vm_disks([sr for sr in srs if not sr.is_shared()])

    def main_sr_uuid(self) -> str:
        """ Main SR is the default SR, the first local SR, or a specific SR depending on data.py's DEFAULT_SR. """
        try:
            from data import DEFAULT_SR
        except ImportError:
            DEFAULT_SR = 'default'

        sr_uuid = None
        if DEFAULT_SR == 'local':
            hostname = self.xe('host-param-get', {'uuid': self.uuid,
                                                  'param-name': 'name-label'})
            local_sr_uuids = safe_split(
                # xe sr-list doesn't support filtering by host UUID!
                self.xe('sr-list', {'host': hostname, 'minimal': 'true'}),
                ','
            )
            # We don't want a SR added by the test, so choose one that already existed
            pre_existing_local_srs = [SR(sr_uuid, self.pool) for sr_uuid in sorted(local_sr_uuids)
                                      if sr_uuid in self.pool.pre_existing_sr_uuids]
            pre_existing_local_sr_uuids = [sr.uuid for sr in SR.for_vm_disks(pre_existing_local_srs)]
            assert pre_existing_local_sr_uuids, (
                f"DEFAULT_SR=='local' so there must be a pre-existing local SR on host {self}"
            )
            sr_uuid = pre_existing_local_sr_uuids[0]
        elif DEFAULT_SR == 'default':
            sr_uuid = self.pool.param_get('default-SR')
            assert sr_uuid, f"DEFAULT_SR='default' so there must be a default SR on the pool of host {self}"
        else:
            sr_uuid = DEFAULT_SR
            assert self.xe('sr-list', {'uuid': sr_uuid}), f"cannot find SR with UUID {sr_uuid} on host {self}"
        assert sr_uuid != "<not in database>"
        return sr_uuid

    def hostname(self) -> str:
        return self.ssh('hostname')

    def call_plugin(self, plugin_name: str, function: str,
                    args: dict[str, str] | None = None) -> str:
        params: XeParams = {
            'host-uuid': self.uuid,
            'plugin': plugin_name,
            'fn': function
        }
        if args is not None:
            for k, v in args.items():
                params['args:%s' % k] = v
        return self.xe('host-call-plugin', params)

    def join_pool(self, pool: Pool) -> None:
        master = pool.master
        self.xe('pool-join', {
            'master-address': master.hostname_or_ip,
            'master-username': master.user,
            'master-password': master.password
        })
        wait_for(
            lambda: self.uuid in pool.hosts_uuids(),
            f"Wait for joining host {self} to appear in joined pool {master}."
        )
        pool.hosts.append(Host(pool, pool.host_ip(self.uuid)))
        # Do not use `self.is_enabled` since it'd ask the XAPI of hostB1 before the join...
        wait_for(
            lambda: strtobool(master.xe('host-param-get', {'uuid': self.uuid, 'param-name': 'enabled'})),
            f"Wait for pool {master} to see joined host {self} as enabled."
        )
        self.pool = pool

    def activate_smapi_driver(self, driver: str) -> None:
        sm_plugins = self.ssh(f'grep [[:space:]]*sm-plugins[[:space:]]*=[[:space:]]* {XAPI_CONF_FILE}').splitlines()
        sm_plugin = sm_plugins[-1] + ' ' + driver
        self.ssh(f'echo "{sm_plugin}" > {XAPI_CONF_DIR}/00-XCP-ng-tests-sm-driver-{driver}.conf')
        self.restart_toolstack(verify=True)

    def deactivate_smapi_driver(self, driver: str) -> None:
        self.ssh(f'rm -f {XAPI_CONF_DIR}/00-XCP-ng-tests-sm-driver-{driver}.conf')
        self.restart_toolstack(verify=True)

    def varstore_dir(self) -> str:
        if self.xcp_version < version.parse("8.3"):
            return "/var/lib/uefistored"
        else:
            return "/var/lib/varstored"

    def enable_hsts_header(self) -> None:
        self.ssh(f'echo "hsts_max_age = 63072000" > {XAPI_CONF_DIR}/00-XCP-ng-tests-enable-hsts-header.conf')
        self.restart_toolstack(verify=True)

    def disable_hsts_header(self) -> None:
        self.ssh(f'rm -f {XAPI_CONF_DIR}/00-XCP-ng-tests-enable-hsts-header.conf')
        self.restart_toolstack(verify=True)

    def get_dom0_uuid(self) -> str:
        return self.inventory["CONTROL_DOMAIN_UUID"]

    def get_dom0_vm(self) -> VM:
        if not self._dom0:
            self._dom0 = VM(self.get_dom0_uuid(), self)
        return self._dom0

    def get_sr_from_vdi_uuid(self, vdi_uuid: str) -> SR | None:
        sr_uuid = self.xe("vdi-param-get", {
            "param-name": "sr-uuid",
            "uuid": vdi_uuid,
        })
        if not sr_uuid:
            return None
        return SR(sr_uuid, self.pool)

    def lvs(self, vgName: str | None = None, ignore_MGT: bool = True) -> list[str]:
        ret: list[str] = []
        cmd = 'lvs --noheadings -o LV_NAME'
        if vgName:
            cmd = f'{cmd} {vgName}'
        output = self.ssh(cmd)
        for line in output.splitlines():
            if ignore_MGT and "MGT" in line:
                continue
            ret.append(line.strip())
        return ret

    def pifs(self, device: str | None = None) -> list[PIF]:
        args: XeParams = {
            "host-uuid": self.uuid,
        }

        if device is not None:
            args["device"] = device

        return [PIF(uuid, self) for uuid in safe_split(self.xe("pif-list", args, minimal=True))]

    def tunnels(self) -> list[Tunnel]:
        return [Tunnel(self, uuid) for uuid in safe_split(self.xe("tunnel-list", {}, minimal=True))]

    def create_bond(self, network: Network, pifs: list[PIF], mode: str | None = None) -> Bond:
        args: XeParams = {
            'network-uuid': network.uuid,
            'pif-uuids': ','.join([pif.uuid for pif in pifs]),
        }

        if mode is not None:
            args['mode'] = mode

        uuid = self.xe("bond-create", args, minimal=True)
        logging.info(f"[{self}] New Bond: {uuid}")

        return Bond(self, uuid)

    def create_network(self, label: str, description: str | None = None) -> Network:
        args: XeParams = {
            'name-label': label,
        }

        if description is not None:
            args['name-description'] = description

        logging.info(f"[{self}] Creating network '{label}'")
        uuid = self.xe("network-create", args, minimal=True)
        logging.info(f"[{self}] New Network: {uuid}")

        return Network(self, uuid)

    def create_vlan(self, network: Network, pif: PIF, vlan: int) -> VLAN:
        args: XeParams = {
            'network-uuid': network.uuid,
            'pif-uuid': pif.uuid,
            'vlan': str(vlan),
        }

        untagged_pif_uuid = self.xe("vlan-create", args, minimal=True)
        uuid = self.xe("pif-param-get", {
            "uuid": untagged_pif_uuid,
            "param-name": "vlan-master-of",
        })
        logging.info(f"New VLAN: {uuid} (untagged-pif: {untagged_pif_uuid})")

        return VLAN(self, uuid)

    def create_tunnel(self, network: Network, pif: PIF, protocol: str) -> Tunnel:
        args: XeParams = {
            'network-uuid': network.uuid,
            'pif-uuid': pif.uuid,
            'protocol': protocol,
        }

        access_pif_uuid = self.xe("tunnel-create", args, minimal=True)
        uuid = self.xe("pif-param-get", {
            "uuid": access_pif_uuid,
            "param-name": "tunnel-access-PIF-of",
        })
        logging.info(f"New Tunnel: {uuid} (access-pif: {access_pif_uuid})")

        return Tunnel(self, uuid)
