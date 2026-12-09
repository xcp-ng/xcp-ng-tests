from __future__ import annotations

import codecs
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from itertools import islice

import paramiko
import pyte

from lib.boot import customize_grub, customize_isolinux
from lib.commands import ssh
from lib.common import wait_for
from lib.vm import VM

from typing import Any, Iterator, Self

BUFFER_READ_SIZE = 4096
logging.getLogger("paramiko").setLevel(logging.WARNING)

class IgnorePolicy(paramiko.MissingHostKeyPolicy):
    """
    Paramiko policy that accepts any host key
    """

    def missing_host_key(self, client: paramiko.SSHClient, hostname: str, key: paramiko.PKey) -> None:
        pass

# Regex for `/tmp/install-log``
INSTALL_FAILED = re.compile(r"INFO\s+\[[-0-9 :]+\] INSTALL FAILED\.")
NEW_PHASE_READING_PACKAGE_INFORMATION = re.compile(r"DISPATCH: NEW PHASE: Reading package information")
NEW_PHASE_COMPLETING_INSTALLATION = re.compile(r"DISPATCH: NEW PHASE: Completing installation")
INSTALLATION_COMPLETED_SUCCESSFULLY = re.compile(r"The installation completed successfully")
RESTORING_BACKUP = re.compile(r"Restoring backup")
DATA_RESTORATION_COMPLETE = re.compile(r"Data restoration complete.  About to re-install bootloader.")

class ScreenError(Exception):
    pass

# Escape sequences of terminal output: CSI sequences, charset selections, and other two-character sequences
TERMINAL_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[()][0-9A-Za-z]|[@-_])")
# Cursor positioning: GRUB and the UEFI firmware place each line of their screens with it, not with line feeds
CURSOR_POSITION = re.compile(r"\x1b\[[0-9;]*[Hf]")
# Control characters, but tabs and line feeds
CONTROL_CHARACTER = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# Padding to the end of a screen row, after which the terminal wraps to the next row without a line feed
ROW_PADDING = re.compile(r" {16,}")
# Spaces at the end of lines, left by screens cleared with spaces
TRAILING_SPACES = re.compile(r"[ \t]+\n")
# Empty lines, and lines that only draw a box, such as the frame of GRUB's menu: in ASCII, or with box-drawing
# characters, among which "─┐" in CP437 reads as "Ŀ" in UTF-8
BOX_OR_EMPTY_LINE = re.compile(r"^[ +\-|\u2500-\u257f\u013f]*(?:\n|\Z)", re.MULTILINE)

def _decode_as_cp437(error: UnicodeError) -> tuple[str, int]:
    if not isinstance(error, UnicodeDecodeError):
        raise error
    return error.object[error.start:error.end].decode("cp437"), error.end

# The console of the UEFI firmware writes box-drawing characters, such as the frame of GRUB's menu, in CP437
codecs.register_error("serial-cp437", _decode_as_cp437)

def serial_text(output: bytes) -> str:
    """
    Return the text of raw serial line output, without its escape sequences and control characters.

    Cursor positioning and the padding to the end of a screen row become line feeds, so that each line of a screen
    gets its own line. Empty lines and the lines that only draw a box are dropped. Bytes that aren't valid UTF-8 are
    read as CP437.
    """
    text = output.decode(errors="serial-cp437")
    text = CONTROL_CHARACTER.sub("", TERMINAL_ESCAPE.sub("", CURSOR_POSITION.sub("\n", text)))
    text = TRAILING_SPACES.sub("\n", ROW_PADDING.sub("\n", text))
    return BOX_OR_EMPTY_LINE.sub("", text)

@dataclass
class InstallerVM:
    vm: VM
    dom_id: int
    residence_client: paramiko.SSHClient
    console_channel: paramiko.Channel
    console_screen: pyte.Screen
    console_stream: pyte.ByteStream
    ssh_client: paramiko.SSHClient | None = None
    stabilize_time: float = 1.0

    @classmethod
    def connect(cls, vm: VM) -> InstallerVM:
        # Get the domain corresponding to the host VM
        residence_host = vm.get_residence_host()
        dom_id = int(residence_host.xe(
            'vm-param-get',
            {'uuid': vm.uuid, 'param-name': 'dom-id'},
        ))

        # Connect to residence host
        residence_client = paramiko.SSHClient()
        logging.info(f"Open an SSH channel to {residence_host.hostname_or_ip}")
        residence_client.set_missing_host_key_policy(IgnorePolicy())
        residence_client.connect(residence_host.hostname_or_ip, username='root')
        residence_transport = residence_client.get_transport()
        assert residence_transport is not None

        # Allocate a pty and connect it to the serial line of the installer VM
        logging.info(f"Connecting to installer VM using serial line in domain {dom_id} on {residence_host}")
        console_channel = residence_transport.open_session()
        columns, lines = (100, 32) if vm.is_uefi else (80, 24)
        console_channel.get_pty(term='vt100', width=columns, height=lines)
        command = f"xl console -t serial {dom_id}"
        logging.debug(f"Run command {command!r}")
        console_channel.exec_command(command.encode())
        console_channel.settimeout(30.0)

        # Prepare terminal emulator
        screen = pyte.Screen(columns=columns, lines=lines)
        screen.define_charset("U", "(")
        stream = pyte.ByteStream(screen)
        stream.select_other_charset("@")

        return cls(vm, dom_id, residence_client, console_channel, screen, stream)

    def cleanup(self) -> None:
        if self.ssh_client is not None:
            self.ssh_client.close()
        self.console_channel.close()
        self.residence_client.close()

    def customize_boot(self, vmlinuz_config: str) -> None:
        if self.vm.is_uefi:
            customize_grub(self, vmlinuz_config)
        else:
            customize_isolinux(self, vmlinuz_config)

    def ssh_connect_with_ci_key(self) -> None:
        from data import HOST_DEFAULT_PASSWORD, TEST_SSH_PUBKEY

        # Add CI key
        assert self.vm.ip is not None
        logging.info(f"Add CI keys to {self.vm.ip}")
        with paramiko.SSHClient() as password_client:
            password_client.set_missing_host_key_policy(IgnorePolicy())
            password_client.connect(
                self.vm.ip, username='root', password=HOST_DEFAULT_PASSWORD, allow_agent=False, look_for_keys=False
            )
            stdin, stdout, stderr = password_client.exec_command(
                f'mkdir -p /root/.ssh && echo "{TEST_SSH_PUBKEY}" > /root/.ssh/authorized_keys'
            )
            exit_status = stdout.channel.recv_exit_status()
            assert exit_status == 0

        # Connect with pubkey authentication
        self.ssh_client = paramiko.SSHClient()
        self.ssh_client.set_missing_host_key_policy(IgnorePolicy())
        self.ssh_client.connect(self.vm.ip, username='root')

    def refresh_screen(self) -> None:
        self.read_console()

    def read_console(self) -> bytes:
        """Feed the screen with what the serial line printed since the last read, and return it."""
        output = bytearray()
        while self.console_channel.recv_ready():
            data = self.console_channel.recv(BUFFER_READ_SIZE)
            self.console_stream.feed(data)
            output += data
        return bytes(output)

    def has_content_on_screen(self, pattern: str) -> bool:
        return any(pattern in line for line in self.console_screen.display)

    def wait_for_screen_content(self, pattern: str) -> None:
        while not self.has_content_on_screen(pattern):
            try:
                data = self.console_channel.recv(BUFFER_READ_SIZE)
            except TimeoutError as e:
                timeout = self.console_channel.gettimeout()
                raise self.screen_error(f"The serial line printed nothing for {timeout:.0f} s, "
                                        f"waiting for {pattern!r}") from e
            if not data:
                raise self.screen_error(f"The serial line closed while waiting for {pattern!r}")
            self.console_stream.feed(data)

    def wait_for_screen_to_settle(self) -> None:
        time.sleep(self.stabilize_time)
        self.refresh_screen()

    def wait_for_screen_to_stabilize(self) -> None:
        time.sleep(self.stabilize_time)
        while self.console_channel.recv_ready():
            self.refresh_screen()
            time.sleep(self.stabilize_time)

    def send_to_console(self, data: str) -> None:
        self.console_channel.send(data.encode())

    def screen_error(self, message: str) -> ScreenError:
        return ScreenError(f"{message}:\n{self.show_screen()}")

    def debug_screen(self, title: str) -> None:
        logging.debug(f"{title}:\n{self.show_screen()}")

    def show_screen(self) -> str:
        ANSI_RESET = "\033[0m"
        ANSI_BOLD = "\033[1m"
        ANSI_REVERSE = "\033[7m"

        columns = self.console_screen.columns

        # 1. Draw the top border
        result = ["┌" + "─" * columns + "┐"]

        # 2. Draw each row with left and right borders
        for row_idx in range(self.console_screen.lines):
            row = self.console_screen.buffer[row_idx]

            # Start with the left border wall
            row_str = "│"

            for col_idx in range(columns):
                char = row[col_idx]

                fmt = ""
                if char.bold:
                    fmt += ANSI_BOLD
                if char.reverse:
                    fmt += ANSI_REVERSE

                if fmt:
                    row_str += f"{fmt}{char.data}{ANSI_RESET}"
                else:
                    row_str += char.data

            # Cap the line with the right border wall
            row_str += "│"

            result.append(row_str)

        # 3. Draw the bottom border
        result.append("└" + "─" * columns + "┘")
        return "\n".join(result)

class InstallationFailed(Exception):
    @classmethod
    def ended_before(cls, pattern: re.Pattern[str]) -> InstallationFailed:
        return cls(f"The installer process ended before logging {pattern.pattern!r}")

    @classmethod
    def check(cls, line: str, following_lines: Iterator[str]) -> None:
        if not INSTALL_FAILED.search(line):
            return
        lines = [line]
        if isinstance(following_lines, paramiko.ChannelFile):
            following_lines.channel.settimeout(1)
        try:
            for line in following_lines:
                lines.append(line)
        except TimeoutError:
            pass
        raise cls("\n".join(lines))


class AnswerFile:
    def __init__(self, kind: str, /):
        from data import BASE_ANSWERFILES
        defn = BASE_ANSWERFILES[kind]
        self.defn = self._normalize_structure(defn)  # type: ignore

    def write_xml(self, filename: str) -> None:
        etree = ET.ElementTree(self._defn_to_xml_et(self.defn))
        etree.write(filename)

    # chainable mutators for lambdas

    def top_append(self, *defs: dict[str, Any] | None) -> Self:
        for defn in defs:
            if defn is None:
                continue
            self.defn['CONTENTS'].append(self._normalize_structure(defn))
        return self

    def top_setattr(self, attrs: dict[str, Any]) -> Self:
        assert 'CONTENTS' not in attrs
        self.defn.update(attrs)
        return self

    # makes a mutable deep copy of all `contents`
    @staticmethod
    def _normalize_structure(defn: dict[str, Any]) -> dict[str, Any]:
        assert isinstance(defn, dict), f"{defn!r} is not a dict"
        assert 'TAG' in defn, f"{defn} has no TAG"

        # type mutation through nearly-shallow copy
        new_defn: dict[str, Any] = {
            'TAG': defn['TAG'],
            'CONTENTS': [],
        }
        for key, value in defn.items():
            if key == 'CONTENTS':
                if isinstance(value, str):
                    new_defn['CONTENTS'] = value
                else:
                    new_defn['CONTENTS'] = [
                        AnswerFile._normalize_structure(item)
                        for item in value
                        if item is not None
                    ]
            elif key == 'TAG':
                pass            # already copied
            else:
                new_defn[key] = value

        return new_defn

    # convert to a ElementTree.Element tree suitable for further
    # modification before we serialize it to XML
    @staticmethod
    def _defn_to_xml_et(defn: dict[str, Any], *, parent: ET.Element | None = None) -> ET.Element:
        assert isinstance(defn, dict)
        defn = dict(defn)
        name = defn.pop('TAG')
        assert isinstance(name, str)
        contents = defn.pop('CONTENTS', ())
        assert isinstance(contents, (str, list))
        element = ET.Element(name, {}, **defn)
        if parent is not None:
            parent.append(element)
        if isinstance(contents, str):
            element.text = contents
        else:
            for content in contents:
                AnswerFile._defn_to_xml_et(content, parent=element)
        return element


@dataclass
class LogLineWaitTracker:
    max_reported_waits: int = 5
    reported_wait_threshold: float = 10.0
    previous_timestamp: float | None = None
    previous_line: str | None = None
    longest_waits: list[tuple[float, float, str, str]] = field(default_factory=list)

    def track(self, lines: Iterator[str], *, ignore_previous_line_timestamp: bool = False) -> Iterator[str]:
        if ignore_previous_line_timestamp:
            self.previous_timestamp = None
            self.previous_line = None
        for line in lines:
            self.record(line)
            yield line

    def record(self, line: str) -> None:
        line = line.removesuffix("\n")
        now = time.monotonic()
        previous = self.previous_timestamp
        previous_line = self.previous_line
        self.previous_timestamp = now
        self.previous_line = line
        if previous is None:
            return

        assert previous_line is not None
        delay = now - previous
        if delay >= self.reported_wait_threshold:
            logging.info(
                f"Observed {delay:.1f}s wait between the following log lines:\n"
                f"  > {previous_line}\n"
                f"  > {line}"
            )

        self.longest_waits.append((delay, now, previous_line, line))
        # Identify the longest waits by sorting by delay (descending)
        self.longest_waits.sort(reverse=True)
        # Keep only the top N longest waits
        del self.longest_waits[self.max_reported_waits:]
        # Sort chronologically by timestamp for display
        self.longest_waits.sort(key=lambda x: x[1])

    def log_longest_waits(self, *, context: str) -> None:
        if not self.longest_waits:
            logging.debug(f"Longest waits for {context}: no live log lines received")
            return

        waits = "\n".join(
            f"  * {delay:.1f}s between:\n"
            f"    > {before}\n"
            f"    > {after}"
            for delay, _, before, after in self.longest_waits
        )
        logging.debug(f"Longest waits for {context}:\n{waits}")

def poweroff(ip: str) -> None:
    ssh(ip, "nohup sh -c 'sleep 2 && poweroff' >/dev/null 2>&1 &")

# The IP in the login banner that XCP-ng's update-issue writes in /etc/issue:
#   You can connect to this system using one of the following network
#   addresses:
#
#   192.0.2.10
LOGIN_BANNER_IP = re.compile(r"addresses:\s+(\d+\.\d+\.\d+\.\d+)\s")

def wait_for_login_banner_ip(host_vm: VM, timeout_secs: int = 10 * 60) -> str:
    """
    Return the IP in the login banner on the serial line of the nested host, once it shows there.

    systemd starts a getty on hvc0, which goes to the serial line: the installer, booted with console=hvc0 last, made
    the serial entry the default boot entry. The getty's login banner, /etc/issue, shows the management IP, which
    update-issue writes at boot and on each DHCP event. Before the host gets its IP, it reads "IP address not
    configured" instead.

    The getty of XCP-ng 8 prints its banner again on each Enter, but the one of XCP-ng 9 only prints its prompt
    again: it prints its banner when it starts. So read the serial line without a break for the whole wait, as the
    pool host drops what it prints while nothing reads it, and press Enter at each check. Everything it prints gets
    logged, so that a host that never shows its IP shows what it prints instead, such as a boot that stopped or a
    banner without an IP.
    """
    serial_line = InstallerVM.connect(host_vm)
    text = ""

    def banner_ip() -> str:
        nonlocal text
        serial_line.send_to_console("\r")
        output = serial_text(serial_line.read_console())
        if output.strip():
            logging.debug("The serial line printed:\n%s", output)
        # Keep the end of the previous reads: a banner can arrive over two checks
        text = text[-4096:] + output
        match = LOGIN_BANNER_IP.search(text)
        return match.group(1) if match else ""

    try:
        return wait_for(banner_ip, "Wait for the IP address in the login banner on the serial line",
                        timeout_secs=timeout_secs, retry_delay_secs=5)
    finally:
        serial_line.cleanup()


def monitor_install(installer: InstallerVM) -> None:
    assert installer.ssh_client is not None
    wait_tracker = LogLineWaitTracker()

    logging.info("Get the PID of the installer")
    _, stdout, stderr = installer.ssh_client.exec_command("pgrep -f -o 'python.? /opt/xensource/installer/init'")
    pid_string = stdout.read().decode().strip()
    assert stdout.channel.recv_exit_status() == 0, stderr.read().decode()
    assert pid_string, "pgrep returned empty PID"
    pid = int(pid_string)

    logging.info("Check content of /tmp/install-log")
    _, stdout, stderr = installer.ssh_client.exec_command("cat /tmp/install-log")
    content = stdout.read()
    length = len(content)
    assert stdout.channel.recv_exit_status() == 0, stderr.read().decode()

    lines = [raw_line.decode() for raw_line in content.splitlines()]
    package_phase_started = False
    for i, line in enumerate(lines):
        logging.debug(f"> {line.rstrip()}")
        if NEW_PHASE_READING_PACKAGE_INFORMATION.search(line):
            package_phase_started = True
        InstallationFailed.check(line, islice(lines, i + 1, None))

    if package_phase_started:
        logging.info("Install preparation succeeded")

    logging.info(f"Start monitoring /tmp/install-log with PID {pid} on {installer.vm.ip}")
    _, stdout, stderr = installer.ssh_client.exec_command(
        f"tail -f /tmp/install-log --pid {pid} -c +{length+1}",
        timeout=30 * 60,
        bufsize=1,
    )

    if not package_phase_started:
        for line in wait_tracker.track(stdout):
            logging.debug(f"> {line.rstrip()}")
            InstallationFailed.check(line, stdout)
            if NEW_PHASE_READING_PACKAGE_INFORMATION.search(line):
                break
        else:
            raise InstallationFailed.ended_before(NEW_PHASE_READING_PACKAGE_INFORMATION)
        logging.info("Install preparation succeeded")

    for line in wait_tracker.track(stdout):
        logging.debug(f"> {line.rstrip()}")
        InstallationFailed.check(line, stdout)
        if NEW_PHASE_COMPLETING_INSTALLATION.search(line):
            break
    else:
        raise InstallationFailed.ended_before(NEW_PHASE_COMPLETING_INSTALLATION)
    logging.info("RPM installation succeeded")

    for line in wait_tracker.track(stdout):
        logging.debug(f"> {line.rstrip()}")
        InstallationFailed.check(line, stdout)
        if INSTALLATION_COMPLETED_SUCCESSFULLY.search(line):
            break
    else:
        raise InstallationFailed.ended_before(INSTALLATION_COMPLETED_SUCCESSFULLY)
    logging.info("System installation succeeded")

    # Decrease back to 1 minute
    stdout.channel.settimeout(60)

    for line in wait_tracker.track(stdout):
        logging.debug(f"> {line.rstrip()}")
        InstallationFailed.check(line, stdout)
    logging.info("The installer process has terminated")
    wait_tracker.log_longest_waits(context=f"install on {installer.vm.ip}")

def monitor_upgrade(installer: InstallerVM) -> None:
    # So far the upgrade monitoring process is similar to the install process
    monitor_install(installer)

def monitor_restore(installer: InstallerVM) -> None:
    assert installer.ssh_client is not None
    wait_tracker = LogLineWaitTracker()

    logging.info("Get the PID of the installer")
    _, stdout, stderr = installer.ssh_client.exec_command("pgrep -f -o 'python /opt/xensource/installer/init'")
    pid_string = stdout.read().decode().strip()
    assert stdout.channel.recv_exit_status() == 0, stderr.read().decode()
    assert pid_string, "pgrep returned empty PID"
    pid = int(pid_string)

    logging.info("Check content of /tmp/install-log")
    _, stdout, stderr = installer.ssh_client.exec_command("cat /tmp/install-log")
    content = stdout.read()
    length = len(content)
    assert stdout.channel.recv_exit_status() == 0, stderr.read().decode()

    lines = [raw_line.decode() for raw_line in content.splitlines()]
    restoring_backup_started = False
    for i, line in enumerate(lines):
        logging.debug(f"> {line.rstrip()}")
        if RESTORING_BACKUP.search(line):
            restoring_backup_started = True
        InstallationFailed.check(line, islice(lines, i + 1, None))

    if restoring_backup_started:
        logging.info("Restoring backup started")

    logging.info(f"Start monitoring /tmp/install-log with PID {pid} on {installer.vm.ip}")
    _, stdout, stderr = installer.ssh_client.exec_command(
        f"tail -f /tmp/install-log --pid {pid} -c +{length+1}",
        timeout=2 * 60,
        bufsize=1,
    )

    if not restoring_backup_started:
        for line in wait_tracker.track(stdout):
            logging.debug(f"> {line.rstrip()}")
            InstallationFailed.check(line, stdout)
            if RESTORING_BACKUP.search(line):
                break
        else:
            raise InstallationFailed.ended_before(RESTORING_BACKUP)
        logging.info("Restoring backup started")

    # Increase timeout to 5 minutes for this section
    stdout.channel.settimeout(5 * 60)

    for line in wait_tracker.track(stdout):
        logging.debug(f"> {line.rstrip()}")
        InstallationFailed.check(line, stdout)
        if DATA_RESTORATION_COMPLETE.search(line):
            break
    else:
        raise InstallationFailed.ended_before(DATA_RESTORATION_COMPLETE)
    logging.info("Data restoration succeeded")

    # Refresh screen
    installer.refresh_screen()
    installer.debug_screen("Restore completing screen")

    # Wait for restore completed screen
    logging.info("Wait for restore completed screen")
    installer.wait_for_screen_content("┤ Restore Complete ├")
    installer.wait_for_screen_to_stabilize()
    installer.debug_screen(f"Restore completed screen:\n{installer.show_screen()}")

    installer.send_to_console("\r")

    # Decrease back to 1 minute
    stdout.channel.settimeout(60)

    for line in wait_tracker.track(stdout, ignore_previous_line_timestamp=True):
        logging.debug(f"> {line.rstrip()}")
        InstallationFailed.check(line, stdout)
    logging.info("The installer process has terminated")
    wait_tracker.log_longest_waits(context=f"restore on {installer.vm.ip}")
