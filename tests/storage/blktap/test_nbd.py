from __future__ import annotations

import pytest

import logging
import time

from lib.blktap import TapCtl
from lib.common import MiB, wait_for
from tests.storage.blktap import NbdClient, wait_for_tapdisk_exit

from typing import TYPE_CHECKING, Any, Generator

if TYPE_CHECKING:
    from lib.common import Defer
    from lib.host import Host

# The NBD server of tapdisk, through its unix socket in dom0
# (/var/run/blktap-control/nbd<pid>.<minor>), with the NBD client of nbd_client.py run in dom0.
#
# Requirements:
# - an XCP-ng host with blktap and python3 in dom0

# the size of the images of the image fixture
IMAGE_SIZE = 100 * MiB
# the block sizes announced by tapdisk: min, preferred, max
BLOCK_SIZES = [512, 4096, 2 * MiB]
# the max request accepted, above the announced one: the default max of the protocol
MAX_REQUEST = 32 * MiB
# the buffers of the requests of a client
CLIENT_MAX_BUFFERS = 32 * MiB
NBD_REP_ACK = 1
# fixed newstyle and no zeroes
NBD_GLOBAL_FLAGS = 3

# a spinning tapdisk logs ~120k lines per second: a short wait is enough to see it
SPIN_OBSERVATION_SECS = 2

@pytest.fixture
def raw_image_path(host: Host) -> Generator[str, None, None]:
    """A 64 MiB raw image in dom0 /tmp, allocated so that the reads go to the disk."""
    path = host.ssh('mktemp /tmp/blktap-test-XXXXXX.raw')
    host.ssh(f'dd if=/dev/zero of={path} bs=1M count=64 status=none')
    yield path
    host.ssh(f'rm -f {path}')

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['vhd'], indirect=True)
@pytest.mark.parametrize('scenario', ['overlapping', 'options'])
def test_nbd_client_leaving_during_handshake(
    host: Host, image: str, tapctl: TapCtl, nbd_client_script: str, defer: Defer, scenario: str
) -> None:
    """The tapdisk doesn't spin and serves NBD clients after one left during the handshake."""
    # blktap commit "tapdisk: nbdserver: fix the handshake error paths spinning on EBADF":
    #   the handshake callback used to work on a fd shared by the whole server, overwritten by
    #   every new client, and the option negotiation error path enabled the client on the fd it
    #   had just closed. In both cases a closed fd stayed registered in the scheduler, which then
    #   spun on select() failing with EBADF, using a whole CPU and logging ~120k lines per second.
    pid, minor = tapctl.create(image)
    client = NbdClient(host, nbd_client_script, pid, minor)
    log_path = f'/var/log/blktap/tapdisk.{pid}.log'
    # a spinning tapdisk would fill /var/log within minutes: kill it without
    # waiting for the teardown of tapctl, which would go through its control
    # socket, then remove its log
    defer(lambda: host.ssh(f'rm -f {log_path}'))
    defer(lambda: host.ssh(f'kill -9 {pid}', check=False))

    logging.info(f"NBD clients leaving during the handshake ({scenario}) on {client.socket}")
    if scenario == 'overlapping':
        # two handshakes at the same time, the first client leaves before sending its flags
        client.run('overlapping')
    else:
        # a client leaves during the option negotiation
        client.run('leave', step='after-flags')

    # nothing to wait for: the log of the tapdisk is read after a fixed time
    time.sleep(SPIN_OBSERVATION_SECS)
    ebadf_lines = int(host.ssh(f'grep -c "Bad file descriptor" {log_path} || true'))
    assert ebadf_lines == 0, \
        f"tapdisk {pid} logged {ebadf_lines} EBADF lines: it spins on a closed fd"

    size = client.run('handshake', handshake='export-name')['size']
    assert size == IMAGE_SIZE, \
        f"the NBD server of tapdisk {pid} exports {size} bytes, expected {IMAGE_SIZE}"

    # the control socket answers: the tapdisk releases its VBD and exits
    tapctl.close(pid, minor, timeout=30)
    tapctl.detach(pid, minor)
    wait_for_tapdisk_exit(host, pid)
    tapctl.free(minor)

@pytest.mark.no_vm
def test_close_with_nbd_reads_in_flight(
    host: Host, raw_image_path: str, tapctl: TapCtl, nbd_client_script: str, defer: Defer
) -> None:
    """Closing the image with NBD reads in flight disconnects the client, tapdisk survives."""
    # blktap commit "tapdisk: wait for the NBD requests in flight before closing an image":
    #   tap-ctl close freed the NBD servers while their clients still had requests in flight.
    #   When such a request completed, its callback used the freed server, and tapdisk crashed:
    #   the VBD could then not be unplugged anymore.
    pid, minor = tapctl.create(f"aio:{raw_image_path}")
    client = NbdClient(host, nbd_client_script, pid, minor)
    defer(client.cleanup)

    logging.info(f"Keep NBD reads in flight on {client.socket}")
    reader = client.start('reads-until-closed')
    # the whole image read once: the reads are going on
    wait_for(lambda: tapctl.stats(pid, minor)['secs'][0] >= 64 * MiB // 512,
             "Wait for the NBD reads to reach tapdisk", timeout_secs=30)

    logging.info(f"Close the image of tapdisk {pid} with NBD reads in flight")
    tapctl.close(pid, minor, timeout=30)
    # the client stops when the server closes its connection, and fails on a bad reply
    reader.wait()

    assert host.ssh_with_result(f'test -d /proc/{pid}').returncode == 0, \
        f"tapdisk {pid} died after closing its image with NBD reads in flight"
    tapctl.detach(pid, minor)
    wait_for_tapdisk_exit(host, pid)
    tapctl.free(minor)

# a client stops for HOLD_SECS, while the tapdisk is probed for PROBE_SECS
HOLD_SECS = 4
PROBE_SECS = 3
# the probes of a responsive tapdisk get their answers within MAX_PROBE_MS, and the
# tapdisk stays mostly idle: it neither blocks nor spins
MAX_PROBE_MS = 2000
MAX_IDLE_CPU = 20

def assert_responsive(probe: dict[str, Any], situation: str) -> None:
    """The probes of the NBD client got their answers in time, without the tapdisk spinning."""
    assert probe['alive'], \
        f"the tapdisk died {situation}"
    for name, result in probe['probes'].items():
        assert not result['failure'], \
            f"{name} probe of the tapdisk failed {situation}: {result['failure']}"
        assert result['count'] > 0 and result['max_ms'] < MAX_PROBE_MS, \
            f"{name} probe of the tapdisk took {result['max_ms']} ms {situation}"
    assert probe['cpu'] < MAX_IDLE_CPU, \
        f"the tapdisk used {probe['cpu']:.0f}% CPU {situation}: it spins"

def assert_nbd_server_alive(nbd_client: NbdClient, situation: str) -> None:
    """New NBD clients, tap-ctl list and the block device are served, the tapdisk is idle."""
    assert_responsive(nbd_client.run('probe', secs=1), situation)

def tapdisk_sockets(host: Host, pid: int) -> int:
    return int(host.ssh(f'ls -l /proc/{pid}/fd | grep -c socket:'))

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2', 'vhd'], indirect=True)
def test_nbd_handshake_go(nbd_client: NbdClient) -> None:
    """The fixed newstyle handshake: NBD_OPT_LIST, NBD_OPT_INFO, NBD_OPT_GO, then a read."""
    # The handshake of the current clients (libnbd, qemu): they follow what the server
    # announces, so it must announce what it really accepts, such as a minimum block size of
    # 512 since it refuses unaligned requests, or they get their connection closed.
    result = nbd_client.run('handshake', handshake='go')
    assert result['gflags'] == NBD_GLOBAL_FLAGS, \
        f"the greeting announces the flags {result['gflags']:#x}, expected {NBD_GLOBAL_FLAGS:#x}"
    assert len(result['exports']) == 1, \
        f"NBD_OPT_LIST lists {result['exports']}, expected one export"
    assert result['info_size'] == result['size'] == IMAGE_SIZE, \
        f"the export size is {result['info_size']} with NBD_OPT_INFO, {result['size']} with NBD_OPT_GO, " \
        f"expected {IMAGE_SIZE}"
    assert result['block_sizes'] == BLOCK_SIZES, \
        f"the block sizes announced are {result['block_sizes']}, expected {BLOCK_SIZES}"
    assert result['read_error'] == 0, \
        f"a read after the handshake failed with error {result['read_error']}"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2', 'vhd'], indirect=True)
@pytest.mark.parametrize('handshake', ['export-name', 'export-name-zeroes'])
def test_nbd_handshake_export_name(nbd_client: NbdClient, handshake: str) -> None:
    """The handshake with NBD_OPT_EXPORT_NAME, with and without NBD_FLAG_C_NO_ZEROES, then a read."""
    # The handshake of the older clients, which can't ask for the block sizes. The reply has a
    # different length with and without NBD_FLAG_C_NO_ZEROES: a server getting it wrong
    # shifts the whole stream that follows.
    result = nbd_client.run('handshake', handshake=handshake)
    assert result['size'] == IMAGE_SIZE, \
        f"the export size is {result['size']}, expected {IMAGE_SIZE}"
    assert result['read_error'] == 0, \
        f"a read after the handshake failed with error {result['read_error']}"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2', 'vhd'], indirect=True)
def test_nbd_read_write(nbd_client: NbdClient) -> None:
    """Writes of all the sizes up to the max block size, read back with simple and structured replies."""
    # The data must survive the round trip at every size the server accepts, on the same
    # connections: the requests reuse their data buffer, so a small request after a large one
    # must neither return stale data nor write it. Simple and structured replies are built
    # differently by the server.
    result = nbd_client.run('rw')
    assert result['written'] == 5, \
        f"only {result['written']} writes of the 5 succeeded"
    assert result['mismatches'] == [], \
        f"the data read back differ from the data written: {result['mismatches']}"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2', 'vhd'], indirect=True)
def test_nbd_structured_read(nbd_client: NbdClient) -> None:
    """Structured replies to reads: a last chunk with NBD_REPLY_FLAG_DONE, the data of simple replies."""
    # Structured replies are what libnbd and qemu ask for: they must give the same data as
    # simple replies, and the last chunk must carry NBD_REPLY_FLAG_DONE, without which the
    # client waits for more chunks.
    for read in nbd_client.run('structured-read')['reads']:
        what = f"read of {read['length']}@{read['offset']}"
        assert read['structured'] and read['error'] == 0, \
            f"{what}: structured {read['structured']}, error {read['error']}"
        assert read['done'], \
            f"{what}: the last chunk doesn't have NBD_REPLY_FLAG_DONE"
        assert read['same_data'], \
            f"{what}: the data differ from a simple reply"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['vhd'], indirect=True)
def test_nbd_block_status(nbd_client: NbdClient) -> None:
    """NBD_CMD_BLOCK_STATUS on base:allocation all over the export, and with NBD_CMD_FLAG_REQ_ONE."""
    # The block status is how a client, such as a backup, skips the unallocated parts of a
    # disk: the extents must cover the whole export, without a gap, and with
    # NBD_CMD_FLAG_REQ_ONE the client asks for one extent only, to probe a single block.
    # only the VHD driver implements the block status
    result = nbd_client.run('block-status')
    assert 'failed' not in result, \
        f"the block status failed: {result.get('failed')}"
    assert result['covered'] == IMAGE_SIZE, \
        f"the extents cover {result['covered']} bytes, expected {IMAGE_SIZE}"
    assert result['req_one_extents'] == 1, \
        f"{result['req_one_extents']} extents in the reply with NBD_CMD_FLAG_REQ_ONE, expected 1"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2', 'vhd'], indirect=True)
def test_nbd_split_request(nbd_client: NbdClient) -> None:
    """A read header sent byte by byte, a write payload sent in pieces with pauses."""
    # A socket doesn't guarantee that a message arrives in one piece: the server must put a
    # request header and a write payload back together from as many reads as it takes,
    # without blocking in between.
    result = nbd_client.run('split-request')
    assert result['read'] == [77, 0], \
        f"the read sent byte by byte got the reply (handle, error) {result['read']}"
    assert result['write'] == [78, 0], \
        f"the write sent in pieces got the reply (handle, error) {result['write']}"
    assert result['same_data'], \
        "the data read back differ from the write sent in pieces"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2'], indirect=True)
@pytest.mark.parametrize('how', ['close', 'reset'])
@pytest.mark.parametrize('step', ['before-greeting', 'half-flags', 'half-option-header', 'half-go-payload',
                                  'list-not-read'])
def test_nbd_client_leaving_handshake(nbd_client: NbdClient, step: str, how: str) -> None:
    """The tapdisk keeps serving after a client left in the middle of the handshake."""
    # A client can disappear at any point: a crash, a backup killed, a network error. Whatever
    # the state of its handshake, the server must release its connection, without spinning on
    # its closed fd or blocking the other users of the tapdisk, the VBD of the VM included.
    nbd_client.run('leave', step=step, how=how)
    assert_nbd_server_alive(nbd_client, f"after a client left the handshake ({step}, {how})")

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2'], indirect=True)
@pytest.mark.parametrize('how', ['close', 'reset'])
@pytest.mark.parametrize('what', ['reads', 'write'])
def test_nbd_client_leaving_requests(nbd_client: NbdClient, what: str, how: str) -> None:
    """The tapdisk keeps serving after a client left with reads in flight or a write payload half sent."""
    # The same with requests in flight: their replies must go neither to the closed fd nor to
    # another connection that got the same fd number, and a write payload half received must
    # be dropped.
    nbd_client.run('close-in-flight', what=what, how=how)
    assert_nbd_server_alive(nbd_client, f"after a client left ({what} in flight, {how})")

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2'], indirect=True)
def test_nbd_opt_abort(nbd_client: NbdClient) -> None:
    """NBD_OPT_ABORT: the server acknowledges it and closes the connection."""
    # NBD_OPT_ABORT ends the handshake of a client that only lists the exports (nbdinfo
    # --list): it waits for the acknowledgement, then for the connection to be closed.
    result = nbd_client.run('opt-abort')
    assert result['reply'] == NBD_REP_ACK, \
        f"NBD_OPT_ABORT got the reply {result['reply']:#x}, expected NBD_REP_ACK"
    assert result['closed'], \
        "the server didn't close the connection after NBD_OPT_ABORT"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2'], indirect=True)
@pytest.mark.parametrize('case', [
    'bad-magic', 'unknown-option', 'starttls', 'structured-reply-with-payload', 'list-meta-context',
    'option-length-4g', 'go-export-name-too-long', 'go-65535-info-requests', 'meta-export-name-too-long',
    'meta-query-too-long', 'meta-query-count-too-large', 'meta-truncated',
])
def test_nbd_invalid_option(nbd_client: NbdClient, case: str) -> None:
    """An invalid option gets an error reply or the connection closed, and the tapdisk keeps serving."""
    # The handshake comes from a client not trusted yet: every length it gives must be checked
    # against the option, or a bad one makes the server wait for data that never comes,
    # allocate what was announced, or read past its buffer (bad NBD_OPT_SET_META_CONTEXT
    # lengths crashed tapdisk). An error reply or a close are both fine, as long as the other
    # users of the tapdisk don't notice.
    result = nbd_client.run('option', case=case)
    assert result['outcome'] in ('error', 'closed'), \
        f"the invalid option {case} got the outcome {result}"
    assert_nbd_server_alive(nbd_client, f"after the invalid option {case}")

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2'], indirect=True)
@pytest.mark.parametrize('case', [
    'bad-magic', 'unaligned-offset', 'unaligned-length', 'zero-length', 'past-the-end', 'across-the-end',
    'offset-2-63', 'read-4g', 'flush', 'trim', 'cache', 'write-zeroes', 'unknown-command', 'unknown-flags',
])
def test_nbd_invalid_request(nbd_client: NbdClient, case: str) -> None:
    """An invalid request gets an error reply or the connection closed, and the tapdisk keeps serving."""
    # A request the server can't honour must not be served approximately: an unaligned one was
    # rounded down, the wrong data read or written, and a short reply broke the stream. One out
    # of the export or of the announced limits must not reach the image, and the VBD of the VM,
    # served by the same tapdisk, must not notice.
    result = nbd_client.run('request', case=case)
    assert result['outcome'] in ('error', 'closed'), \
        f"the invalid request {case} got the outcome {result}"
    assert_nbd_server_alive(nbd_client, f"after the invalid request {case}")

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2'], indirect=True)
@pytest.mark.parametrize('handshake', ['go', 'go-without-block-size', 'export-name'])
def test_nbd_max_request_size(nbd_client: NbdClient, handshake: str) -> None:
    """Reads up to 32 MiB are served, a larger one closes the connection, whatever the handshake."""
    # a client that didn't ask for the block sizes may assume the default max of the protocol,
    # 32 MiB: tapdisk accepts it, above the 2 MiB announced
    for length in (BLOCK_SIZES[2], MAX_REQUEST):
        result = nbd_client.run('read-size', handshake=handshake, length=length)
        assert result == {'outcome': 'read', 'length': length}, \
            f"a read of {length} bytes got the outcome {result}"
    result = nbd_client.run('read-size', handshake=handshake, length=MAX_REQUEST + 512)
    assert result['outcome'] == 'closed', \
        f"a read larger than {MAX_REQUEST} bytes got the outcome {result}"

# The region written every other piece: as many reads of the max block size as a client keeps
# in flight
FRAGMENTED_LENGTH = 8 * BLOCK_SIZES[2]

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2', 'vhd'], indirect=True)
@pytest.mark.parametrize('stride', [512, 64 * 1024])
@pytest.mark.parametrize('clients', [1, 4])
def test_nbd_fragmented_read(nbd_client: NbdClient, stride: int, clients: int) -> None:
    """Reads of the max block size, 8 in flight per client, on an image with every other piece written."""
    # blktap commit "nbdserver: queue the reads and writes in parts of 256 KiB":
    #   the VHD driver splits a request into sub-requests, one per range of its bitmap, taken
    #   from a pool of 352. With every other sector written, a read of 2 MiB needs 2048 of them:
    #   it failed with EBUSY and was retried whole until it timed out, 2 minutes later, while the
    #   client gives up after 30 s (TIMEOUT of nbd_client.py). 4 clients take from the same pool.
    # Every other 64 KiB, the default cluster size of QCOW2, leaves every other cluster
    # unallocated. The 64 KiB pieces on a VHD and the 512 bytes ones on a QCOW2 image, where a
    # write allocates a whole cluster, are controls.
    result = nbd_client.run('fragment', stride=stride, length=FRAGMENTED_LENGTH)
    assert result['errors'] == 0, \
        f"{result['errors']} of the {result['written']} writes of {stride} bytes failed"

    readers = [nbd_client.start('fragmented-read', stride=stride, length=FRAGMENTED_LENGTH, depth=8)
               for _ in range(clients)]
    for i, reader in enumerate(readers):
        result = reader.wait()
        assert not result['timeout'], \
            f"client {i}: no reply in 30 s to the reads at {result['pending']}"
        assert result['errors'] == [], \
            f"client {i}: reads failed: {result['errors']}"
        assert result['mismatches'] == [], \
            f"client {i}: reads got wrong data: {result['mismatches']}"
        logging.info("client %d: %d reads of %d bytes in %s s",
                     i, result['reads'], BLOCK_SIZES[2], result['secs'])

def tapdisk_peak_memory(nbd_client: NbdClient) -> int:
    """The peak resident memory of the tapdisk of nbd_client, in bytes."""
    return int(nbd_client.host.ssh(f"awk '/^VmHWM:/ {{print $2}}' /proc/{nbd_client.pid}/status")) * 1024

# The region written every other sector, read in requests of the max accepted
MAX_REQUEST_LENGTH = 2 * MAX_REQUEST
# What the tapdisk may allocate besides the buffers of the requests during the reads, on a VHD
PEAK_MEMORY_MARGIN = 8 * MiB

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2', 'vhd'], indirect=True)
@pytest.mark.parametrize('clients', [1, 4])
def test_nbd_max_request_pipelined(nbd_client: NbdClient, image: str, clients: int) -> None:
    """Reads of 32 MiB, 4 in flight per client, on a fragmented image: served within 32 MiB of buffers per client."""
    # Without a limit, the 4 requests in flight of a client would be 128 MiB of buffers. With it,
    # a request of 32 MiB waits for the previous one to complete.
    result = nbd_client.run('fragment', stride=512, length=MAX_REQUEST_LENGTH)
    assert result['errors'] == 0, \
        f"{result['errors']} of the {result['written']} writes of a sector failed"

    peak = tapdisk_peak_memory(nbd_client)
    readers = [nbd_client.start('fragmented-read', stride=512, length=MAX_REQUEST_LENGTH,
                                size=MAX_REQUEST, passes=2, depth=8)
               for _ in range(clients)]
    for i, reader in enumerate(readers):
        result = reader.wait()
        assert not result['timeout'], \
            f"client {i}: no reply in 30 s to the reads at {result['pending']}"
        assert result['errors'] == [], \
            f"client {i}: reads failed: {result['errors']}"
        assert result['mismatches'] == [], \
            f"client {i}: reads got wrong data: {result['mismatches']}"
        logging.info("client %d: %d reads of %d bytes in %s s",
                     i, result['reads'], MAX_REQUEST, result['secs'])

    growth = tapdisk_peak_memory(nbd_client) - peak
    logging.info("peak memory of the tapdisk grown by %d MiB", growth // MiB)
    # The QCOW2 driver adds the stacks of its coroutines, 1 MiB each, one per part of 256 KiB in
    # flight and kept in a pool: only the VHD driver shows the buffers of the requests alone.
    if not image.startswith('vhd:'):
        return
    assert growth <= clients * CLIENT_MAX_BUFFERS + PEAK_MEMORY_MARGIN, \
        f"the peak memory of the tapdisk grew by {growth // MiB} MiB with {clients} clients, " \
        f"above {CLIENT_MAX_BUFFERS // MiB} MiB of buffers per client"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2', 'vhd'], indirect=True)
@pytest.mark.parametrize('step', ['handshake-half-flags', 'handshake-half-option-header',
                                  'handshake-option-payload-missing', 'handshake-half-go-payload'])
def test_nbd_stalled_handshake(nbd_client: NbdClient, step: str) -> None:
    """A client stopping in the middle of the handshake doesn't block the tapdisk."""
    # A client can stop sending at any point: stuck, slow, or on purpose. tapdisk used to
    # receive the NBD messages with blocking loops in its event loop: a client stopping in the
    # middle of one froze the whole tapdisk, the I/O of the VBD and its control socket included
    # (xapi-nbd runs tap-ctl list for each new connection).
    stalled = nbd_client.start('stall', step=step, hold=HOLD_SECS)
    assert_responsive(nbd_client.run('probe', secs=PROBE_SECS), f"while a client stalls ({step})")
    # the server may wait for the client, or close its connection after a timeout
    result = stalled.wait()
    assert result['outcome'] in ('served', 'closed'), \
        f"the client that stalled got the outcome {result}"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2', 'vhd'], indirect=True)
def test_nbd_stalled_request_header(nbd_client: NbdClient) -> None:
    """A client stopping in the middle of a request header doesn't block the tapdisk."""
    # As in test_nbd_stalled_handshake, in a request header: once the client goes on, its read
    # must be served as if nothing happened.
    stalled = nbd_client.start('stall', step='half-request-header', hold=HOLD_SECS)
    assert_responsive(nbd_client.run('probe', secs=PROBE_SECS), "while a client stalls in a request header")
    result = stalled.wait()
    assert result == {'outcome': 'served'}, \
        f"the read completed after the stall got the outcome {result}"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2', 'vhd'], indirect=True)
@pytest.mark.parametrize('step', ['write-payload-missing', 'write-payload-half'])
def test_nbd_stalled_write(nbd_client: NbdClient, step: str) -> None:
    """A client stopping in the middle of a write doesn't block the tapdisk, then completes the write."""
    # As in test_nbd_stalled_handshake, in a write: once the client goes on, the payload
    # received in several parts must be written whole.
    stalled = nbd_client.start('stall', step=step, hold=HOLD_SECS)
    assert_responsive(nbd_client.run('probe', secs=PROBE_SECS), f"while a client stalls ({step})")
    result = stalled.wait()
    assert result == {'outcome': 'served', 'same_data': True}, \
        f"the write completed after the stall got the outcome {result}"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2'], indirect=True)
def test_nbd_stalled_write_left(host: Host, nbd_client: NbdClient) -> None:
    """A client leaving in the middle of a write payload: its connection is released."""
    # The server waiting for the rest of a write payload must still notice the end of the
    # connection: otherwise it keeps the connection, its buffers and its fd until the tapdisk
    # exits. The number of sockets of the tapdisk shows it.
    sockets = tapdisk_sockets(host, nbd_client.pid)
    stalled = nbd_client.start('stall', step='write-payload-half', hold=1, ending='leave')
    stalled.wait()
    wait_for(lambda: tapdisk_sockets(host, nbd_client.pid) == sockets,
             "Wait for the tapdisk to release the connection of the client", timeout_secs=10, retry_delay_secs=1)
    assert_nbd_server_alive(nbd_client, "after a client left in the middle of a write")

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2', 'vhd'], indirect=True)
@pytest.mark.parametrize('length', [4096, 2 * MiB], ids=['4k', '2m'])
def test_nbd_slow_reader(nbd_client: NbdClient, length: int) -> None:
    """A client not reading its replies doesn't block the tapdisk, and gets them all later."""
    # tapdisk used to send its replies with a blocking send(): a client not reading them froze the
    # whole tapdisk, the I/O of the VBD and its control socket included
    reader = nbd_client.start('slow-reader', length=length, hold=HOLD_SECS)
    assert_responsive(nbd_client.run('probe', secs=PROBE_SECS), "while a client doesn't read its replies")
    result = reader.wait()
    assert result['replies'] == result['sent'] and result['same_handles'], \
        f"the client that didn't read its replies got {result}"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2', 'vhd'], indirect=True)
def test_nbd_slow_consumer(nbd_client: NbdClient) -> None:
    """Replies received slowly, in small pieces: each arrives whole, with the right data."""
    # A client reading slowly gets its replies in many small pieces: the server must resume
    # each reply where the previous send stopped, its header, its data and each chunk of a
    # structured reply, or the client gets a reply mixed with the next one.
    result = nbd_client.run('slow-consumer')
    for kind in ('simple', 'structured'):
        assert result[kind]['mismatches'] == 0, \
            f"{result[kind]['mismatches']} {kind} replies of {result[kind]['reads']} received slowly are wrong"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2'], indirect=True)
def test_nbd_pause(nbd_client: NbdClient) -> None:
    """Across a pause of the tapdisk: nothing served during the pause, everything after."""
    # tap-ctl pause stops the I/O of the image, for instance while a snapshot changes it: the
    # image may be another one at the unpause. Nothing may be served during the pause, not even
    # a new client, and everything received meanwhile must be served after it: the clients
    # must only notice a delay.
    result = nbd_client.run('pause')
    assert not result['request_served_in_pause'], \
        "a request was served during the pause"
    assert not result['new_client_served_in_pause'], \
        "a new client was served during the pause"
    for what in ('request', 'handshake', 'new_client', 'first_client'):
        assert result[what], \
            f"after the unpause, the {what.replace('_', ' ')} sent during the pause was not served"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2'], indirect=True)
def test_nbd_pause_no_free_request(nbd_client: NbdClient) -> None:
    """A client with all its requests in flight across a pause gets all its replies, and its next ones."""
    # its requests are released once their replies are sent: the unpause used to read its next
    # request with no free request, and closed its connection
    result = nbd_client.run('pause-no-free-request')
    assert result['replies'] == result['sent'], \
        f"the client got {result['replies']} replies of {result['sent']} after the pause"

def no_negotiation_receiver(host: Host, nbd_client: NbdClient) -> str:
    """The fd receiver of the NBD server without negotiation of the tapdisk, if it has one."""
    fd_receiver = f'/var/run/blktap-control/nbdserver-new-nohk{nbd_client.pid}.{nbd_client.minor}'
    if host.ssh_with_result(f'test -S {fd_receiver}').returncode != 0:
        pytest.skip("this tapdisk has no NBD server without negotiation")
    return fd_receiver

# xapi-nbd (Lwt) passes its socket with O_NONBLOCK set: the tapdisk must work the same either way
@pytest.mark.parametrize('nonblock', [False, True], ids=['blocking_fd', 'nonblocking_fd'])
@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2'], indirect=True)
def test_nbd_no_negotiation(host: Host, nbd_client: NbdClient, nonblock: bool) -> None:
    """The NBD server without negotiation, through its fd receiver: served at once, until the end of the session."""
    # xapi-nbd negotiates with the client itself, then hands the socket over to this server:
    # the reply to the export name must come without waiting for any option. The connection to
    # the fd receiver is how xapi-nbd knows that the session is over: it must stay open until
    # then, and be closed at the end.
    fd_receiver = no_negotiation_receiver(host, nbd_client)
    result = nbd_client.run('no-negotiation', fdpass=fd_receiver, nonblock=int(nonblock))
    assert result['size'] == IMAGE_SIZE, \
        f"the export size is {result['size']}, expected {IMAGE_SIZE}"
    assert result['read_error'] == 0, \
        f"a read of the session failed with error {result['read_error']}"
    assert result['receiver_open'], \
        "the connection to the fd receiver was closed before the end of the session"
    assert result['receiver_closed'], \
        "the connection to the fd receiver stayed open after the end of the session"

@pytest.mark.parametrize('nonblock', [False, True], ids=['blocking_fd', 'nonblocking_fd'])
@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2'], indirect=True)
@pytest.mark.parametrize('length', [4096, 2 * MiB], ids=['4k', '2m'])
def test_nbd_no_negotiation_slow_reader(host: Host, nbd_client: NbdClient, nonblock: bool, length: int) -> None:
    """A client of the server without negotiation not reading its replies doesn't block or spin the tapdisk."""
    # tapdisk used to need a blocking socket: with one passed with O_NONBLOCK, a client not reading
    # its replies made it spin on EAGAIN
    fd_receiver = no_negotiation_receiver(host, nbd_client)
    reader = nbd_client.start('no-negotiation-slow-reader', fdpass=fd_receiver, nonblock=int(nonblock),
                              length=length, hold=HOLD_SECS)
    assert_responsive(nbd_client.run('probe', secs=PROBE_SECS), "while a client doesn't read its replies")
    result = reader.wait()
    assert result['replies'] == result['sent'] and result['same_handles'], \
        f"the client that didn't read its replies got {result}"

@pytest.mark.no_vm
@pytest.mark.parametrize('image', ['qcow2'], indirect=True)
def test_nbd_oldstyle(nbd_client: NbdClient) -> None:
    """The oldstyle negotiation, through the fd receiver of the oldstyle NBD server, then a read."""
    # The oldstyle negotiation, the first version of the protocol, has its own NBD server in
    # tapdisk: it must keep working for the clients still using it, as long as tapdisk has it.
    fd_receiver = f'/var/run/blktap-control/nbdserver{nbd_client.pid}.{nbd_client.minor}'
    result = nbd_client.run('oldstyle', fdpass=fd_receiver)
    assert result['magic'], \
        "the oldstyle greeting doesn't start with NBDMAGIC and the oldstyle magic"
    assert result['size'] == IMAGE_SIZE, \
        f"the export size is {result['size']}, expected {IMAGE_SIZE}"
    assert result['read_error'] == 0, \
        f"a read after the oldstyle negotiation failed with error {result['read_error']}"
