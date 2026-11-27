#!/usr/bin/env python3
# NBD client for the tests of the NBD server of tapdisk, copied to dom0 and run there: dom0 has
# python 3.6, and only the standard library. It does the exchanges given on its command line,
# then prints what it observed as JSON on its last output line, for the test to check.
#
# See https://github.com/NetworkBlockDevice/nbd/blob/master/doc/proto.md

import argparse
import json
import random
import socket
import struct
import sys
import time

from typing import Any, Dict, List, Tuple

NBD_MAGIC = 0x4e42444d41474943  # "NBDMAGIC"
NBD_OPT_MAGIC = 0x49484156454f5054  # "IHAVEOPT"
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

class Nbd:
    """A newstyle NBD connection, with low level helpers to break the protocol."""

    def __init__(self, path: str, timeout: float = TIMEOUT) -> None:
        self.timeout = timeout
        self.s = connect(path, timeout)
        self.size = 0
        self.gflags = 0
        self.no_zeroes = False
        self.block_sizes = (0, 0, 0)
        self.next_handle = 1

    def recv(self, size: int) -> bytes:
        chunks = []
        got = 0
        while got < size:
            chunk = self.s.recv(size - got)
            if not chunk:
                raise EOFError(f"connection closed by the server after {got}/{size} bytes")
            chunks.append(chunk)
            got += len(chunk)
        return b''.join(chunks)

    def send(self, data: bytes) -> None:
        self.s.sendall(data)

    def close(self) -> None:
        self.s.close()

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

COMMANDS = {
    'handshake': cmd_handshake,
    'rw': cmd_rw,
    'structured-read': cmd_structured_read,
    'block-status': cmd_block_status,
    'split-request': cmd_split_request,
}

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=sorted(COMMANDS))
    parser.add_argument('--socket', help="unix socket of the NBD server")
    parser.add_argument('--handshake', default='go')
    args = parser.parse_args()
    print(json.dumps(COMMANDS[args.command](args)))
    sys.stdout.flush()

if __name__ == '__main__':
    main()
