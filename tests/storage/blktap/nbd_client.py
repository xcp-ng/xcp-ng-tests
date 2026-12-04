#!/usr/bin/env python3
# NBD client for the tests of the NBD server of tapdisk, copied to dom0 and run there: dom0 has
# python 3.6, and only the standard library. It does the exchanges given on its command line,
# then prints what it observed as JSON on its last output line, for the test to check.
#
# See https://github.com/NetworkBlockDevice/nbd/blob/master/doc/proto.md

import argparse
import json
import os
import random
import socket
import struct
import subprocess
import sys
import threading
import time

from typing import Any, Callable, Dict, List, Tuple

NBD_MAGIC = 0x4e42444d41474943  # "NBDMAGIC"
NBD_OPT_MAGIC = 0x49484156454f5054  # "IHAVEOPT"
NBD_OLD_VERSION = 0x0000420281861253
NBD_REP_MAGIC = 0x3e889045565a9
NBD_REQUEST_MAGIC = 0x25609513
NBD_SIMPLE_REPLY_MAGIC = 0x67446698
NBD_STRUCTURED_REPLY_MAGIC = 0x668e33ef

NBD_FLAG_FIXED_NEWSTYLE = 1 << 0
NBD_FLAG_NO_ZEROES = 1 << 1

NBD_OPT_EXPORT_NAME = 1
NBD_OPT_ABORT = 2
NBD_OPT_LIST = 3
NBD_OPT_STARTTLS = 5
NBD_OPT_INFO = 6
NBD_OPT_GO = 7
NBD_OPT_STRUCTURED_REPLY = 8
NBD_OPT_LIST_META_CONTEXT = 9
NBD_OPT_SET_META_CONTEXT = 10

NBD_REP_ACK = 1
NBD_REP_SERVER = 2
NBD_REP_INFO = 3
NBD_REP_META_CONTEXT = 4
NBD_REP_ERR_BIT = 0x80000000

NBD_INFO_EXPORT = 0
NBD_INFO_BLOCK_SIZE = 3

NBD_CMD_READ = 0
NBD_CMD_WRITE = 1
NBD_CMD_DISC = 2
NBD_CMD_FLUSH = 3
NBD_CMD_TRIM = 4
NBD_CMD_CACHE = 5
NBD_CMD_WRITE_ZEROES = 6
NBD_CMD_BLOCK_STATUS = 7

NBD_CMD_FLAG_REQ_ONE = 1 << 3

NBD_REPLY_FLAG_DONE = 1 << 0
NBD_REPLY_TYPE_OFFSET_DATA = 1
NBD_REPLY_TYPE_OFFSET_HOLE = 2
NBD_REPLY_TYPE_BLOCK_STATUS = 5

SECTOR = 512
MiB = 1024 * 1024
TIMEOUT = 30

class ProtocolError(Exception):
    pass

class Reply:
    def __init__(self, handle: int, error: int, data: bytes, chunks: List[Tuple[int, int, bytes]],
                 structured: bool) -> None:
        self.handle = handle
        self.error = error
        self.data = data
        self.chunks = chunks  # structured replies: (type, flags, payload) of each chunk
        self.structured = structured

def connect(path: str, timeout: float) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(path)
    return s

def pass_socket(path: str, timeout: float, nonblock: bool) -> Tuple[socket.socket, socket.socket]:
    """
    Pass one end of a socketpair to a tapdisk fd receiver, as xapi-nbd does: with O_NONBLOCK on
    the passed end if nonblock, as xapi-nbd (Lwt) does. Return our end and the connection to the
    fd receiver.
    """
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    receiver = connect(path, timeout)
    try:
        theirs.setblocking(not nonblock)
        receiver.sendmsg([b'xcp-ng-tests\0'],
                         [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack('i', theirs.fileno()))])
    except BaseException:
        receiver.close()
        ours.close()
        raise
    finally:
        theirs.close()
    ours.settimeout(timeout)
    return ours, receiver

class Nbd:
    """A newstyle NBD connection, with low level helpers to break the protocol."""

    def __init__(self, path: str, timeout: float = TIMEOUT, fdpass: bool = False, nonblock: bool = False,
                 keep_receiver: bool = False) -> None:
        self.timeout = timeout
        self.receiver = None  # fdpass and keep_receiver: the connection to the fd receiver
        if fdpass:
            self.s, receiver = pass_socket(path, timeout, nonblock)
            if keep_receiver:
                self.receiver = receiver
            else:
                # the fd receiver closes the connection once it got the fd
                try:
                    receiver.recv(1)
                finally:
                    receiver.close()
        else:
            self.s = connect(path, timeout)
        self.size = 0
        self.gflags = 0
        self.no_zeroes = False
        self.block_sizes = (0, 0, 0)
        self.next_handle = 1
        # to receive the replies slowly: at most recv_chunk bytes at a time, recv_delay apart
        self.recv_chunk = 4 * MiB
        self.recv_delay = 0.0

    def recv(self, size: int) -> bytes:
        chunks = []
        got = 0
        while got < size:
            if self.recv_delay:
                time.sleep(self.recv_delay)
            chunk = self.s.recv(min(size - got, self.recv_chunk))
            if not chunk:
                raise EOFError(f"connection closed by the server after {got}/{size} bytes")
            chunks.append(chunk)
            got += len(chunk)
        return b''.join(chunks)

    def send(self, data: bytes) -> None:
        self.s.sendall(data)

    def close(self) -> None:
        self.s.close()

    def reset(self) -> None:
        """Close the connection without waiting for the data not sent yet."""
        self.s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
        self.s.close()

    def closed_by_server(self, wait: float) -> bool:
        self.s.settimeout(wait)
        try:
            return not self.s.recv(65536)
        except socket.timeout:
            return False
        except OSError:
            return True
        finally:
            self.s.settimeout(self.timeout)

    def greeting(self) -> None:
        magic, version = struct.unpack('>QQ', self.recv(16))
        if magic != NBD_MAGIC or version != NBD_OPT_MAGIC:
            raise ProtocolError(f"not a newstyle greeting: {magic:#x} {version:#x}")
        self.gflags, = struct.unpack('>H', self.recv(2))

    def client_flags(self, no_zeroes: bool = True) -> None:
        flags = NBD_FLAG_FIXED_NEWSTYLE
        if no_zeroes and self.gflags & NBD_FLAG_NO_ZEROES:
            flags |= NBD_FLAG_NO_ZEROES
            self.no_zeroes = True
        self.send(struct.pack('>I', flags))

    def send_option(self, opt: int, payload: bytes = b'', length: int = -1) -> None:
        if length < 0:
            length = len(payload)
        self.send(struct.pack('>QII', NBD_OPT_MAGIC, opt, length) + payload)

    def recv_option_reply(self, opt: int) -> Tuple[int, bytes]:
        magic, reply_opt, reply, length = struct.unpack('>QIII', self.recv(20))
        if magic != NBD_REP_MAGIC or reply_opt != opt:
            raise ProtocolError(f"bad option reply: magic {magic:#x}, option {reply_opt}, expected {opt}")
        return reply, self.recv(length) if length else b''

    def opt_list(self) -> List[str]:
        self.send_option(NBD_OPT_LIST)
        exports = []
        while True:
            reply, data = self.recv_option_reply(NBD_OPT_LIST)
            if reply == NBD_REP_ACK:
                return exports
            if reply != NBD_REP_SERVER:
                raise ProtocolError(f"NBD_OPT_LIST: reply {reply:#x}")
            length, = struct.unpack('>I', data[:4])
            exports.append(data[4:4 + length].decode(errors='replace'))

    def opt_structured_reply(self) -> None:
        self.send_option(NBD_OPT_STRUCTURED_REPLY)
        reply, _ = self.recv_option_reply(NBD_OPT_STRUCTURED_REPLY)
        if reply != NBD_REP_ACK:
            raise ProtocolError(f"NBD_OPT_STRUCTURED_REPLY refused: {reply:#x}")

    def opt_set_meta_context(self, queries: List[bytes]) -> Dict[str, int]:
        payload = struct.pack('>II', 0, len(queries))
        for query in queries:
            payload += struct.pack('>I', len(query)) + query
        self.send_option(NBD_OPT_SET_META_CONTEXT, payload)
        contexts = {}
        while True:
            reply, data = self.recv_option_reply(NBD_OPT_SET_META_CONTEXT)
            if reply == NBD_REP_ACK:
                return contexts
            if reply != NBD_REP_META_CONTEXT:
                raise ProtocolError(f"NBD_OPT_SET_META_CONTEXT: reply {reply:#x}")
            context_id, = struct.unpack('>I', data[:4])
            contexts[data[4:].decode(errors='replace')] = context_id

    def opt_info_go(self, opt: int, infos: Tuple[int, ...] = (NBD_INFO_BLOCK_SIZE,)) -> None:
        self.send_option(opt, struct.pack('>IH', 0, len(infos)) + b''.join(struct.pack('>H', i) for i in infos))
        while True:
            reply, data = self.recv_option_reply(opt)
            if reply == NBD_REP_ACK:
                return
            if reply != NBD_REP_INFO:
                raise ProtocolError(f"option {opt}: reply {reply:#x}")
            info, = struct.unpack('>H', data[:2])
            if info == NBD_INFO_EXPORT:
                self.size, _ = struct.unpack('>QH', data[2:12])
            elif info == NBD_INFO_BLOCK_SIZE:
                self.block_sizes = struct.unpack('>III', data[2:14])

    def opt_export_name(self) -> None:
        self.send_option(NBD_OPT_EXPORT_NAME)
        self.size, _ = struct.unpack('>QH', self.recv(10))
        if not self.no_zeroes:
            self.recv(124)

    def export_name_reply(self) -> None:
        """The reply to NBD_OPT_EXPORT_NAME, sent as soon as the server has the socket (no negotiation)."""
        self.size, _ = struct.unpack('>QH', self.recv(10))
        self.recv(124)

    def handshake(self, structured: bool = False, meta: bool = False, go: bool = True) -> None:
        self.greeting()
        self.client_flags()
        if structured or meta:
            self.opt_structured_reply()
        if meta and 'base:allocation' not in self.opt_set_meta_context([b'base:allocation']):
            raise ProtocolError("base:allocation not granted")
        if go:
            self.opt_info_go(NBD_OPT_GO)
        else:
            self.opt_export_name()

    def send_request(self, cmd: int, offset: int, length: int, flags: int = 0, data: bytes = b'',
                     magic: int = NBD_REQUEST_MAGIC) -> int:
        handle = self.next_handle
        self.next_handle += 1
        self.send(struct.pack('>IHHQQI', magic, flags, cmd, handle, offset, length) + data)
        return handle

    def recv_reply(self, read_length: int = 0, read_offsets: Dict[int, int] = {}) -> Reply:
        """The next reply; read_length and read_offsets ({handle: offset}) rebuild the data of a read."""
        magic, = struct.unpack('>I', self.recv(4))
        if magic == NBD_SIMPLE_REPLY_MAGIC:
            error, handle = struct.unpack('>IQ', self.recv(12))
            data = self.recv(read_length) if read_length and not error else b''
            return Reply(handle, error, data, [], False)
        if magic != NBD_STRUCTURED_REPLY_MAGIC:
            raise ProtocolError(f"bad reply magic {magic:#x}")
        chunks = []
        error = 0
        buf = bytearray(read_length)
        while True:
            flags, chunk_type, handle, length = struct.unpack('>HHQI', self.recv(16))
            payload = self.recv(length) if length else b''
            chunks.append((chunk_type, flags, payload))
            if chunk_type == NBD_REPLY_TYPE_OFFSET_DATA:
                offset, = struct.unpack('>Q', payload[:8])
                start = offset - read_offsets.get(handle, 0)
                if start < 0 or start + length - 8 > read_length:
                    raise ProtocolError(f"OFFSET_DATA {length - 8}@{offset} outside of the read")
                buf[start:start + length - 8] = payload[8:]
            elif chunk_type & (1 << 15):
                error, = struct.unpack('>I', payload[:4])
            if flags & NBD_REPLY_FLAG_DONE:
                return Reply(handle, error, bytes(buf), chunks, True)
            magic, = struct.unpack('>I', self.recv(4))
            if magic != NBD_STRUCTURED_REPLY_MAGIC:
                raise ProtocolError(f"bad chunk magic {magic:#x}")

    def read(self, offset: int, length: int) -> Reply:
        handle = self.send_request(NBD_CMD_READ, offset, length)
        reply = self.recv_reply(length, {handle: offset})
        if reply.handle != handle:
            raise ProtocolError(f"reply for handle {reply.handle}, expected {handle}")
        return reply

    def write(self, offset: int, data: bytes) -> Reply:
        handle = self.send_request(NBD_CMD_WRITE, offset, len(data), data=data)
        reply = self.recv_reply()
        if reply.handle != handle:
            raise ProtocolError(f"reply for handle {reply.handle}, expected {handle}")
        return reply

    def disconnect(self) -> None:
        self.send_request(NBD_CMD_DISC, 0, 0)
        self.close()

def pattern(rng: random.Random, length: int) -> bytes:
    """length bytes of a random 4 KiB pattern, repeated."""
    block = bytes(rng.getrandbits(8) for _ in range(4096))
    return (block * (length // 4096 + 1))[:length]

def reply_outcome(c: Nbd) -> Dict[str, Any]:
    """What the server did with an invalid request: an error reply, a closed connection..."""
    try:
        reply = c.recv_reply()
        return {'outcome': 'error' if reply.error else 'accepted', 'error': reply.error}
    except socket.timeout:
        return {'outcome': 'no reply'}
    except (EOFError, OSError):
        return {'outcome': 'closed'}

# --- correct use of the protocol ---

def cmd_handshake(args: argparse.Namespace) -> Dict[str, Any]:
    c = Nbd(args.socket)
    c.greeting()
    c.client_flags(no_zeroes=args.handshake != 'export-name-zeroes')
    result: Dict[str, Any] = {'gflags': c.gflags}
    if args.handshake == 'go':
        result['exports'] = c.opt_list()
        c.opt_info_go(NBD_OPT_INFO)
        result['info_size'] = c.size
        c.opt_info_go(NBD_OPT_GO)
    else:
        c.opt_export_name()
    result['size'] = c.size
    result['block_sizes'] = list(c.block_sizes)
    result['read_error'] = c.read(0, SECTOR).error
    c.disconnect()
    return result

def cmd_rw(args: argparse.Namespace) -> Dict[str, Any]:
    """Write patterns of all the sizes up to the max block size, read them back."""
    simple = Nbd(args.socket)
    simple.handshake()
    structured = Nbd(args.socket)
    structured.handshake(structured=True)
    rng = random.Random(0)
    written = []
    for length in (SECTOR, 4096, 64 * 1024, MiB, simple.block_sizes[2]):
        offset = rng.randrange((simple.size - length) // SECTOR + 1) * SECTOR
        data = pattern(rng, length)
        if simple.write(offset, data).error:
            return {'failed': f"write {length}@{offset}"}
        written.append((offset, data))
    mismatches = []
    for offset, data in written:
        for c, kind in ((simple, 'simple'), (structured, 'structured')):
            if c.read(offset, len(data)).data != data:
                mismatches.append(f"{kind} read of {len(data)}@{offset}")
    simple.disconnect()
    structured.disconnect()
    return {'written': len(written), 'mismatches': mismatches}

def cmd_structured_read(args: argparse.Namespace) -> Dict[str, Any]:
    c = Nbd(args.socket)
    c.handshake(structured=True)
    simple = Nbd(args.socket)
    simple.handshake()
    reads = []
    for offset, length in ((0, SECTOR), (MiB, MiB), (c.size - 4096, 4096)):
        reply = c.read(offset, length)
        reads.append({'offset': offset, 'length': length, 'structured': reply.structured,
                      'error': reply.error, 'done': bool(reply.chunks and reply.chunks[-1][1] & NBD_REPLY_FLAG_DONE),
                      'same_data': reply.data == simple.read(offset, length).data})
    c.disconnect()
    simple.disconnect()
    return {'reads': reads}

def cmd_block_status(args: argparse.Namespace) -> Dict[str, Any]:
    """base:allocation all over the export, then with REQ_ONE."""
    c = Nbd(args.socket)
    c.handshake(meta=True)

    def block_status(offset: int, length: int, flags: int) -> Tuple[int, List[Tuple[int, int]]]:
        handle = c.send_request(NBD_CMD_BLOCK_STATUS, offset, length, flags)
        reply = c.recv_reply()
        if reply.handle != handle:
            raise ProtocolError(f"reply for handle {reply.handle}, expected {handle}")
        extents = []
        for chunk_type, _, payload in reply.chunks:
            if chunk_type == NBD_REPLY_TYPE_BLOCK_STATUS:
                extents += [struct.unpack('>II', payload[i:i + 8]) for i in range(4, len(payload), 8)]
        return reply.error, extents

    offset = 0
    extents_count = 0
    while offset < c.size:
        error, extents = block_status(offset, min(c.size - offset, 64 * MiB), 0)
        covered = sum(length for length, _ in extents)
        if error or not covered:
            return {'failed': f"block status at {offset}: error {error}, {len(extents)} extents"}
        offset += covered
        extents_count += len(extents)
    _, req_one = block_status(0, min(c.size, 64 * MiB), NBD_CMD_FLAG_REQ_ONE)
    c.disconnect()
    return {'covered': offset, 'extents': extents_count, 'req_one_extents': len(req_one)}

def cmd_split_request(args: argparse.Namespace) -> Dict[str, Any]:
    """A read header sent byte by byte, then a write whose payload comes in pieces."""
    c = Nbd(args.socket)
    c.handshake()
    header = struct.pack('>IHHQQI', NBD_REQUEST_MAGIC, 0, NBD_CMD_READ, 77, 0, SECTOR)
    for i in range(len(header)):
        c.send(header[i:i + 1])
        time.sleep(0.01)
    read = c.recv_reply(SECTOR)
    data = pattern(random.Random(0), 64 * 1024)
    c.send(struct.pack('>IHHQQI', NBD_REQUEST_MAGIC, 0, NBD_CMD_WRITE, 78, 0, len(data)))
    time.sleep(0.2)
    for i in range(0, len(data), 4096):
        c.send(data[i:i + 4096])
        time.sleep(0.01)
    write = c.recv_reply()
    result = {'read': [read.handle, read.error], 'write': [write.handle, write.error],
              'same_data': c.read(0, len(data)).data == data}
    c.disconnect()
    return result

# --- invalid use of the protocol ---

def cmd_leave(args: argparse.Namespace) -> Dict[str, Any]:
    """Leave (close or reset) at a step of the handshake."""
    c = Nbd(args.socket)
    if args.step != 'before-greeting':
        c.greeting()
    if args.step == 'half-flags':
        c.send(b'\0\0')
    elif args.step == 'after-flags':
        c.client_flags()
    elif args.step == 'half-option-header':
        c.client_flags()
        c.send(struct.pack('>Q', NBD_OPT_MAGIC))
    elif args.step == 'half-go-payload':
        c.client_flags()
        c.send(struct.pack('>QII', NBD_OPT_MAGIC, NBD_OPT_GO, 6) + b'\0\0\0')
    elif args.step == 'list-not-read':
        c.client_flags()
        c.send_option(NBD_OPT_LIST)
    if args.how == 'reset':
        c.reset()
    else:
        c.close()
    return {}

def cmd_overlapping(args: argparse.Namespace) -> Dict[str, Any]:
    """Two handshakes at the same time: the first client leaves before sending its flags, then the second."""
    first = Nbd(args.socket)
    first.greeting()
    second = Nbd(args.socket)
    second.greeting()
    first.close()
    second.close()
    return {}

def cmd_opt_abort(args: argparse.Namespace) -> Dict[str, Any]:
    c = Nbd(args.socket)
    c.greeting()
    c.client_flags()
    c.send_option(NBD_OPT_ABORT)
    try:
        reply, _ = c.recv_option_reply(NBD_OPT_ABORT)
    except (EOFError, OSError):
        reply = 0
    return {'reply': reply, 'closed': c.closed_by_server(2)}

def option_payload(case: str) -> Tuple[int, bytes, int]:
    """The option, its payload and the length announced in its header, for each invalid case."""
    return {
        'unknown-option': (0x4242, b'xyz', 3),
        'starttls': (NBD_OPT_STARTTLS, b'', 0),
        'structured-reply-with-payload': (NBD_OPT_STRUCTURED_REPLY, b'1234', 4),
        'list-meta-context': (NBD_OPT_LIST_META_CONTEXT,
                              struct.pack('>III', 0, 1, 15) + b'base:allocation', 27),
        'option-length-4g': (NBD_OPT_GO, b'', 0xffffffff),
        'go-export-name-too-long': (NBD_OPT_GO, struct.pack('>I', 4096) + b'abc', 7),
        'go-65535-info-requests': (NBD_OPT_GO, struct.pack('>IH', 0, 0xffff), 6),
        'meta-export-name-too-long': (NBD_OPT_SET_META_CONTEXT, struct.pack('>I', 0x7fffffff), 4),
        'meta-query-too-long': (NBD_OPT_SET_META_CONTEXT, struct.pack('>III', 0, 1, 0x7fffffff), 12),
        'meta-query-count-too-large': (NBD_OPT_SET_META_CONTEXT, struct.pack('>II', 0, 100000), 8),
        'meta-truncated': (NBD_OPT_SET_META_CONTEXT, b'\0\0', 2),
    }[case]

def cmd_option(args: argparse.Namespace) -> Dict[str, Any]:
    """Send an invalid option: the server must answer an error, or close the connection."""
    c = Nbd(args.socket, timeout=3)
    c.greeting()
    c.client_flags()
    if args.case == 'bad-magic':
        c.send(struct.pack('>QII', 0x1122334455667788, NBD_OPT_GO, 0))
    else:
        opt, payload, length = option_payload(args.case)
        c.send_option(opt, payload, length)
    try:
        _, _, reply, length = struct.unpack('>QIII', c.recv(20))
        c.recv(length)
        return {'outcome': 'error' if reply & NBD_REP_ERR_BIT else 'accepted', 'reply': reply}
    except socket.timeout:
        return {'outcome': 'no reply'}
    except (EOFError, OSError):
        return {'outcome': 'closed'}

def cmd_request(args: argparse.Namespace) -> Dict[str, Any]:
    """Send an invalid request: the server must answer an error, or close the connection."""
    c = Nbd(args.socket, timeout=3)
    c.handshake()
    cmd, offset, length, flags, magic = {
        'bad-magic': (NBD_CMD_READ, 0, SECTOR, 0, 0xdeadbeef),
        'unaligned-offset': (NBD_CMD_READ, 1, SECTOR, 0, NBD_REQUEST_MAGIC),
        'unaligned-length': (NBD_CMD_READ, 0, 100, 0, NBD_REQUEST_MAGIC),
        'zero-length': (NBD_CMD_READ, 0, 0, 0, NBD_REQUEST_MAGIC),
        'past-the-end': (NBD_CMD_READ, c.size, SECTOR, 0, NBD_REQUEST_MAGIC),
        'across-the-end': (NBD_CMD_READ, c.size - SECTOR, 2 * SECTOR, 0, NBD_REQUEST_MAGIC),
        'offset-2-63': (NBD_CMD_READ, 1 << 63, SECTOR, 0, NBD_REQUEST_MAGIC),
        'read-4g': (NBD_CMD_READ, 0, 0xfffffe00, 0, NBD_REQUEST_MAGIC),
        'flush': (NBD_CMD_FLUSH, 0, 0, 0, NBD_REQUEST_MAGIC),
        'trim': (NBD_CMD_TRIM, 0, SECTOR, 0, NBD_REQUEST_MAGIC),
        'cache': (NBD_CMD_CACHE, 0, SECTOR, 0, NBD_REQUEST_MAGIC),
        'write-zeroes': (NBD_CMD_WRITE_ZEROES, 0, SECTOR, 0, NBD_REQUEST_MAGIC),
        'unknown-command': (0x42, 0, SECTOR, 0, NBD_REQUEST_MAGIC),
        'unknown-flags': (NBD_CMD_READ, 0, SECTOR, 0x8000, NBD_REQUEST_MAGIC),
    }[args.case]
    c.send_request(cmd, offset, length, flags, magic=magic)
    return reply_outcome(c)

def cmd_read_size(args: argparse.Namespace) -> Dict[str, Any]:
    """One read of the given length, after a handshake asking the block sizes or not."""
    c = Nbd(args.socket, timeout=10)
    c.greeting()
    c.client_flags()
    if args.handshake == 'export-name':
        c.opt_export_name()
    else:
        c.opt_info_go(NBD_OPT_GO, (NBD_INFO_BLOCK_SIZE,) if args.handshake == 'go' else ())
    try:
        reply = c.read(0, args.length)
        return {'outcome': 'error' if reply.error else 'read', 'length': len(reply.data)}
    except (EOFError, OSError):
        return {'outcome': 'closed'}

def cmd_close_in_flight(args: argparse.Namespace) -> Dict[str, Any]:
    """Leave (close or reset) with reads in flight, or with a write payload half sent."""
    c = Nbd(args.socket)
    c.handshake()
    if args.what == 'reads':
        for i in range(8):
            c.send_request(NBD_CMD_READ, i * MiB, MiB)
    else:
        c.send(struct.pack('>IHHQQI', NBD_REQUEST_MAGIC, 0, NBD_CMD_WRITE, 1, 0, MiB) + b'\0' * (MiB // 2))
    time.sleep(0.5)
    if args.how == 'reset':
        c.reset()
    else:
        c.close()
    return {}

def cmd_reads_until_closed(args: argparse.Namespace) -> Dict[str, Any]:
    """1 MiB reads all over the export, 8 of them always in flight, until the server closes the connection."""
    c = Nbd(args.socket, timeout=10)
    c.handshake()
    blocks = c.size // MiB
    for i in range(8):
        c.send_request(NBD_CMD_READ, i % blocks * MiB, MiB)
    completed = 0
    try:
        while True:
            reply = c.recv_reply(MiB)
            if reply.error:
                raise ProtocolError(f"read {reply.handle} failed with error {reply.error}")
            completed += 1
            c.send_request(NBD_CMD_READ, (completed + 7) % blocks * MiB, MiB)
    except (EOFError, OSError):
        pass
    return {'completed': completed}

def fragment_piece(index: int, stride: int) -> bytes:
    """The data of the index-th piece of stride bytes of the export: its index, repeated."""
    return struct.pack('>Q', index) * (stride // 8)

def fragmented_data(offset: int, length: int, stride: int) -> bytes:
    """What the export holds after cmd_fragment: the even pieces written, the odd ones zero."""
    return b''.join(fragment_piece(o // stride, stride) if o // stride % 2 == 0 else bytes(stride)
                    for o in range(offset, offset + length, stride))

def cmd_fragment(args: argparse.Namespace) -> Dict[str, Any]:
    """Write every other piece of --stride bytes over the first --length bytes, 8 writes in flight."""
    c = Nbd(args.socket)
    c.handshake()
    offsets = range(0, args.length, 2 * args.stride)
    in_flight = 0
    errors = 0
    for offset in offsets:
        if in_flight == 8:
            errors += c.recv_reply().error != 0
            in_flight -= 1
        c.send_request(NBD_CMD_WRITE, offset, args.stride, data=fragment_piece(offset // args.stride, args.stride))
        in_flight += 1
    for _ in range(in_flight):
        errors += c.recv_reply().error != 0
    c.disconnect()
    return {'written': len(offsets), 'errors': errors}

def cmd_fragmented_read(args: argparse.Namespace) -> Dict[str, Any]:
    """Read back what cmd_fragment wrote --passes times, in reads of --size, --depth in flight."""
    c = Nbd(args.socket)
    c.handshake()
    size = args.size or c.block_sizes[2]
    offsets = list(range(0, args.length, size)) * args.passes
    pending: Dict[int, int] = {}  # handle -> offset
    errors = []
    mismatches = []
    start = time.monotonic()
    sent = 0
    try:
        while sent < len(offsets) or pending:
            while sent < len(offsets) and len(pending) < args.depth:
                pending[c.send_request(NBD_CMD_READ, offsets[sent], size)] = offsets[sent]
                sent += 1
            reply = c.recv_reply(size, pending)
            offset = pending.pop(reply.handle)
            if reply.error:
                errors.append(f"{size}@{offset}: error {reply.error}")
            elif reply.data != fragmented_data(offset, size, args.stride):
                mismatches.append(f"{size}@{offset}")
    except socket.timeout:
        return {'timeout': True, 'pending': sorted(pending.values()), 'errors': errors}
    c.disconnect()
    return {'timeout': False, 'reads': len(offsets), 'errors': errors, 'mismatches': mismatches,
            'secs': round(time.monotonic() - start, 1)}

# --- probes of the tapdisk, while a client misbehaves ---

def run_probe(args: List[str], timeout: float) -> None:
    """Run a probe command, killed (not waited for: a stuck dd can't die) after timeout."""
    p = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        rc = p.wait(timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        threading.Thread(target=p.wait, daemon=True).start()
        raise
    if rc:
        raise OSError(f"{args[0]} exited with {rc}")

def probe_nbd(args: argparse.Namespace) -> None:
    c = Nbd(args.socket, timeout=args.secs + 5)
    c.handshake()
    c.read(0, SECTOR)
    c.disconnect()

def probe_control(args: argparse.Namespace) -> None:
    run_probe(['tap-ctl', 'list', '-p', str(args.pid)], args.secs + 5)

def probe_blkdev(args: argparse.Namespace) -> None:
    run_probe(['dd', f'if=/dev/xen/blktap-2/tapdev{args.minor}', 'of=/dev/null', 'bs=4k', 'count=1',
               f'skip={random.randrange(256)}', 'iflag=direct', 'status=none'], args.secs + 5)

def cpu_ticks(pid: int) -> int:
    with open(f'/proc/{pid}/stat') as f:
        fields = f.read().rsplit(')', 1)[1].split()
    return int(fields[11]) + int(fields[12])

def cmd_probe(args: argparse.Namespace) -> Dict[str, Any]:
    """
    For secs seconds, probe the tapdisk in parallel and repeatedly: new NBD clients, its control
    socket (tap-ctl list) and its block device; and measure its CPU usage.
    """
    if not os.path.exists(f'/proc/{args.pid}'):
        return {'alive': False}
    stop = threading.Event()
    results = {}

    def run(name: str, probe: Callable[[argparse.Namespace], None]) -> None:
        latencies = []
        failure = ''
        while not stop.is_set():
            start = time.time()
            try:
                probe(args)
            except Exception as e:
                failure = repr(e)
                break
            latencies.append(time.time() - start)
            stop.wait(0.2)
        results[name] = {'count': len(latencies), 'max_ms': int(max(latencies, default=0) * 1000),
                         'failure': failure}

    threads = [threading.Thread(target=run, args=(name, probe)) for name, probe in
               (('nbd', probe_nbd), ('tap-ctl', probe_control), ('blkdev', probe_blkdev))]
    ticks = cpu_ticks(args.pid)
    for t in threads:
        t.start()
    time.sleep(args.secs)
    alive = os.path.exists(f'/proc/{args.pid}')
    cpu = 100 * (cpu_ticks(args.pid) - ticks) / os.sysconf('SC_CLK_TCK') / args.secs if alive else 0
    stop.set()
    for t in threads:
        t.join()
    return {'alive': alive, 'probes': results, 'cpu': cpu}

# --- clients stalling or reading slowly ---

def cmd_stall(args: argparse.Namespace) -> Dict[str, Any]:
    """Stop in the middle of a message for hold seconds, then send the rest."""
    c = Nbd(args.socket, timeout=10)
    rng = random.Random(0)
    data = pattern(rng, MiB)
    write_header = struct.pack('>IHHQQI', NBD_REQUEST_MAGIC, 0, NBD_CMD_WRITE, 99, 0, len(data))
    go_payload = struct.pack('>IHH', 0, 1, NBD_INFO_BLOCK_SIZE)
    # what is sent before the stall, and the rest
    if args.step.startswith('handshake-'):
        c.greeting()
        flags = struct.pack('>I', NBD_FLAG_FIXED_NEWSTYLE)
        go = struct.pack('>QII', NBD_OPT_MAGIC, NBD_OPT_GO, len(go_payload)) + go_payload
        message = flags + go
        cut = {'handshake-half-flags': 2, 'handshake-half-option-header': 4 + 12,
               'handshake-option-payload-missing': 4 + 16, 'handshake-half-go-payload': 4 + 16 + 6}[args.step]
    else:
        c.handshake()
        if args.step == 'half-request-header':
            message = struct.pack('>IHHQQI', NBD_REQUEST_MAGIC, 0, NBD_CMD_READ, 99, 0, SECTOR)
            cut = 12
        else:
            message = write_header + data
            cut = len(write_header) + (0 if args.step == 'write-payload-missing' else len(data) // 2)
    c.send(message[:cut])
    time.sleep(args.hold)
    if args.ending == 'leave':
        c.close()
        return {}
    try:
        c.send(message[cut:])
        if args.step.startswith('handshake-'):
            while c.recv_option_reply(NBD_OPT_GO)[0] != NBD_REP_ACK:
                pass
            reply = c.read(0, SECTOR)
        else:
            reply = c.recv_reply(SECTOR if args.step == 'half-request-header' else 0)
    except (EOFError, OSError):
        return {'outcome': 'closed'}
    result: Dict[str, Any] = {'outcome': 'error' if reply.error else 'served'}
    if args.step.startswith('write-'):
        result['same_data'] = c.read(0, len(data)).data == data
    return result

def slow_reader(c: Nbd, length: int, hold: float) -> Dict[str, Any]:
    """Keep 16 MiB of reads in flight without reading the replies for hold seconds, then read them."""
    handles = []
    # without blocking: the server stops reading a client whose requests are all in use, then
    # our own send buffer fills up
    c.s.setblocking(False)
    for i in range(min(16 * MiB // length, 128)):
        header = struct.pack('>IHHQQI', NBD_REQUEST_MAGIC, 0, NBD_CMD_READ, c.next_handle,
                             i * length % c.size, length)
        try:
            sent = c.s.send(header)
        except BlockingIOError:
            break
        if sent != len(header):
            c.s.settimeout(c.timeout)
            c.send(header[sent:])
            c.s.setblocking(False)
        handles.append(c.next_handle)
        c.next_handle += 1
    c.s.settimeout(c.timeout)
    time.sleep(hold)
    replies = []
    try:
        for _ in handles:
            replies.append(c.recv_reply(length).handle)
    except (EOFError, OSError) as e:
        return {'sent': len(handles), 'replies': len(replies), 'failure': repr(e)}
    c.disconnect()
    return {'sent': len(handles), 'replies': len(replies), 'same_handles': sorted(replies) == handles}

def cmd_slow_reader(args: argparse.Namespace) -> Dict[str, Any]:
    c = Nbd(args.socket)
    # a small receive buffer: the send buffer of the server fills up quickly
    c.s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    c.handshake()
    return slow_reader(c, args.length, args.hold)

def cmd_slow_consumer(args: argparse.Namespace) -> Dict[str, Any]:
    """Pipelined reads whose replies are received slowly, in 16 KiB pieces: they must arrive whole."""
    length = MiB
    c = Nbd(args.socket)
    c.handshake()
    rng = random.Random(0)
    blocks = [pattern(rng, length) for _ in range(16)]
    for i, data in enumerate(blocks):
        c.write(i * length, data)
    c.disconnect()
    result: Dict[str, Any] = {}
    for structured in (False, True):
        c = Nbd(args.socket)
        c.handshake(structured=structured)
        c.recv_chunk = 16 * 1024
        c.recv_delay = 0.0005
        pending = {}
        mismatches = 0
        for i in range(64):
            block = i % len(blocks)
            pending[c.send_request(NBD_CMD_READ, block * length, length)] = block
        offsets = {handle: block * length for handle, block in pending.items()}
        while pending:
            reply = c.recv_reply(length, offsets)
            block = pending.pop(reply.handle)
            mismatches += reply.error != 0 or reply.data != blocks[block]
        c.disconnect()
        result['structured' if structured else 'simple'] = {'reads': 64, 'mismatches': mismatches}
    return result

# --- clients across a pause of the tapdisk ---

def no_data(c: Nbd, wait: float) -> bool:
    """Nothing received within wait seconds (and the connection still open)."""
    c.s.settimeout(wait)
    try:
        c.s.recv(1, socket.MSG_PEEK)
        return False
    except socket.timeout:
        return True
    finally:
        c.s.settimeout(c.timeout)

def tap_ctl(op: str, args: argparse.Namespace) -> None:
    subprocess.check_call(['tap-ctl', op, '-p', str(args.pid), '-m', str(args.minor)])

def cmd_pause(args: argparse.Namespace) -> Dict[str, Any]:
    """
    Clients across a pause of the tapdisk: a request sent during the pause, a handshake sent
    during the pause, a client connecting during the pause.
    """
    c = Nbd(args.socket)
    c.handshake()
    h = Nbd(args.socket)
    h.greeting()
    tap_ctl('pause', args)
    handle = c.send_request(NBD_CMD_READ, 4096, 4096)
    # the whole handshake, its replies read after the unpause
    h.client_flags()
    h.send_option(NBD_OPT_GO, struct.pack('>IHH', 0, 1, NBD_INFO_BLOCK_SIZE))
    n = Nbd(args.socket)
    result = {'request_served_in_pause': not no_data(c, 2),
              'new_client_served_in_pause': not no_data(n, 1)}
    tap_ctl('unpause', args)
    while h.recv_option_reply(NBD_OPT_GO)[0] != NBD_REP_ACK:
        pass
    reply = c.recv_reply(4096)
    result['request'] = reply.handle == handle and not reply.error
    result['handshake'] = h.read(0, 4096).error == 0
    n.handshake()
    result['new_client'] = n.read(0, 4096).error == 0
    result['first_client'] = c.read(0, 2 * MiB).error == 0
    for x in (c, h, n):
        x.disconnect()
    return result

def cmd_pause_no_free_request(args: argparse.Namespace) -> Dict[str, Any]:
    """A client with all its requests in flight, replies not read, across a pause, then one more."""
    c = Nbd(args.socket)
    c.handshake()
    offsets = {}
    for i in range(8):
        offsets[c.send_request(NBD_CMD_READ, i * 2 * MiB, 2 * MiB)] = i * 2 * MiB
    time.sleep(1)
    tap_ctl('pause', args)
    tap_ctl('unpause', args)
    offsets[c.send_request(NBD_CMD_READ, 16 * MiB, 2 * MiB)] = 16 * MiB
    replies = 0
    try:
        for _ in offsets:
            if not c.recv_reply(2 * MiB, offsets).error:
                replies += 1
    except (EOFError, OSError):
        pass
    return {'sent': len(offsets), 'replies': replies}

# --- the oldstyle negotiation ---

def cmd_oldstyle(args: argparse.Namespace) -> Dict[str, Any]:
    """The oldstyle negotiation (the fd receiver of the oldstyle server), then a read."""
    c = Nbd(args.fdpass, fdpass=True)
    magic, version, size, _ = struct.unpack('>QQQI', c.recv(28))
    c.recv(124)
    result = {'magic': magic == NBD_MAGIC and version == NBD_OLD_VERSION, 'size': size,
              'read_error': c.read(0, 4096).error}
    c.close()
    return result

# --- the server without negotiation (xapi-nbd negotiates itself) ---

def no_negotiation_client(args: argparse.Namespace) -> Nbd:
    """Pass a socket to the fd receiver of the server without negotiation, get the export reply."""
    c = Nbd(args.fdpass, fdpass=True, nonblock=bool(args.nonblock), keep_receiver=True)
    c.export_name_reply()
    return c

def receiver_closed(c: Nbd, wait: float) -> bool:
    """The connection to the fd receiver is closed by the server within wait seconds."""
    assert c.receiver is not None
    c.receiver.settimeout(wait)
    try:
        return c.receiver.recv(1) == b''
    except socket.timeout:
        return False
    except OSError:
        return True

def cmd_no_negotiation(args: argparse.Namespace) -> Dict[str, Any]:
    """
    The server without negotiation: the export reply comes at once, a read is served, and the
    connection to the fd receiver stays open until the end of the session.
    """
    c = no_negotiation_client(args)
    result: Dict[str, Any] = {'size': c.size, 'read_error': c.read(0, 4096).error}
    result['receiver_open'] = not receiver_closed(c, 1)
    c.close()
    result['receiver_closed'] = receiver_closed(c, 10)
    return result

def cmd_no_negotiation_slow_reader(args: argparse.Namespace) -> Dict[str, Any]:
    """The slow-reader client on the server without negotiation."""
    return slow_reader(no_negotiation_client(args), args.length, args.hold)

COMMANDS = {
    'handshake': cmd_handshake,
    'rw': cmd_rw,
    'structured-read': cmd_structured_read,
    'block-status': cmd_block_status,
    'split-request': cmd_split_request,
    'leave': cmd_leave,
    'overlapping': cmd_overlapping,
    'opt-abort': cmd_opt_abort,
    'option': cmd_option,
    'request': cmd_request,
    'read-size': cmd_read_size,
    'close-in-flight': cmd_close_in_flight,
    'reads-until-closed': cmd_reads_until_closed,
    'fragment': cmd_fragment,
    'fragmented-read': cmd_fragmented_read,
    'oldstyle': cmd_oldstyle,
    'no-negotiation': cmd_no_negotiation,
    'no-negotiation-slow-reader': cmd_no_negotiation_slow_reader,
    'probe': cmd_probe,
    'stall': cmd_stall,
    'slow-reader': cmd_slow_reader,
    'slow-consumer': cmd_slow_consumer,
    'pause': cmd_pause,
    'pause-no-free-request': cmd_pause_no_free_request,
}

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=sorted(COMMANDS))
    parser.add_argument('--socket', help="unix socket of the NBD server")
    parser.add_argument('--fdpass', help="fd receiver of the NBD server")
    parser.add_argument('--nonblock', type=int, default=0, help="fdpass: pass an O_NONBLOCK socket (1)")
    parser.add_argument('--pid', type=int, help="pid of the tapdisk")
    parser.add_argument('--minor', type=int, help="minor of the tapdisk")
    parser.add_argument('--handshake', default='go')
    parser.add_argument('--step')
    parser.add_argument('--how', default='close')
    parser.add_argument('--case')
    parser.add_argument('--what', default='reads')
    parser.add_argument('--ending', default='resume')
    parser.add_argument('--length', type=int, default=2 * MiB)
    parser.add_argument('--hold', type=float, default=4)
    parser.add_argument('--secs', type=float, default=3)
    parser.add_argument('--stride', type=int, default=SECTOR)
    parser.add_argument('--depth', type=int, default=8)
    parser.add_argument('--size', type=int, default=0, help="fragmented-read: 0 for the max block size")
    parser.add_argument('--passes', type=int, default=1)
    args = parser.parse_args()
    print(json.dumps(COMMANDS[args.command](args)))
    sys.stdout.flush()

if __name__ == '__main__':
    main()
