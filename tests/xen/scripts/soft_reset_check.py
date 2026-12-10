#!/usr/bin/env python3
# Annotations must be evaluable by python 3.6: builtin generics like list[int] are not.
# ruff: noqa: UP006
"""
Soft reset check, run inside dom0 by tests/xen/test_soft_reset.py.

This file is copied to the host and executed there with the dom0 python3 (3.6 on XCP-ng 8.3), so it must stay
compatible with it. It only needs the Xen libraries already in dom0, through ctypes: nothing is compiled.

Each subcommand creates an empty HVM domain by hand, which no toolstack knows about and which never runs, and
drives arch_domain_soft_reset() on it from dom0 (XSA-548). Usage: soft_reset_check.py regression|xsa-548

"regression": soft reset must keep working.
- shared_info is mapped in the domain's p2m with XENMAPSPACE_shared_info, the domain is shut down with
  SHUTDOWN_soft_reset through SCHEDOP_remote_shutdown, then XEN_DOMCTL_soft_reset replaces the shared_info frame
  with a new page;
- a second soft reset finds shared_info unmapped (INVALID_GFN path);
- shared_info is mapped again, and must still be the same page, then soft reset a third time.

After each step the domain must be alive and not shut down (a failing soft reset crashes it), and the reference
counts of the domain's Xen heap pages (shared_info and grant table frames), read from the 'q' debug key dump,
must be the same as before the soft resets.

"xsa-548": soft reset must refuse a shared_info page it can't take a reference on.
- shared_info is mapped in the domain's p2m, then that frame is released with XENMEM_decrease_reservation (which a
  guest can do on its own frame): guest_remove_page() drops the allocation reference, leaving the shared_info page
  with a reference count of 0. Xen heap pages aren't freed at count 0, so Xen keeps using it.
- On soft reset, page_get_owner_and_reference() fails. A fixed Xen fails the soft reset with EILSEQ and crashes the
  domain, which stays shut down. A vulnerable release Xen puts a reference it didn't take, underflowing the count,
  and resumes the domain; a vulnerable debug Xen hits ASSERT(owner == d) and panics.
  This leaves a vulnerable host with a corrupted page reference count: only run it on hosts that can be rebooted.

Prints a single JSON object on stdout: {"failures": [...], "info": [...]}. A non-empty "failures" list means the
check failed.
"""

import ctypes
import ctypes.util
import json
import mmap
import os
import re
import subprocess
import sys
import uuid

from typing import Any, Callable, Dict, List, Tuple

XEN_DOMCTL_CDF_hvm = 1 << 0
XEN_DOMCTL_CDF_hap = 1 << 1
XEN_X86_EMU_LAPIC = 1 << 0  # PVH-like: no device model needed
XEN_DOMINF_dying = 1 << 0
XEN_DOMINF_hvm_guest = 1 << 1
XEN_DOMINF_shutdown = 1 << 2
XEN_DOMINF_SHUTDOWN_SHIFT = 16
SHUTDOWN_soft_reset = 5
EILSEQ = 84  # Same value in Xen and Linux
XENMAPSPACE_shared_info = 0

# Arbitrary frame in the (empty) guest physical address space where shared_info gets mapped
SHINFO_GFN = 0x1000
# Past the end of struct shared_info on x86 (~0xc40 bytes), in the padding of the page
TOKEN_OFFSET = 0xff0
TOKEN = uuid.uuid4().bytes
PAGE_SIZE = 4096

FAILURES = []  # type: List[str]
INFO = []  # type: List[Any]

class CreateDomain(ctypes.Structure):
    """struct xen_domctl_createdomain, XEN_DOMCTL_INTERFACE_VERSION 0x15 (Xen 4.17), x86."""

    _fields_ = [
        ("ssidref", ctypes.c_uint32),
        ("handle", ctypes.c_uint8 * 16),
        ("flags", ctypes.c_uint32),
        ("iommu_opts", ctypes.c_uint32),
        ("max_vcpus", ctypes.c_uint32),
        ("max_evtchn_port", ctypes.c_uint32),
        ("max_grant_frames", ctypes.c_int32),
        ("max_maptrack_frames", ctypes.c_int32),
        ("grant_opts", ctypes.c_uint32),
        ("vmtrace_size", ctypes.c_uint32),
        ("cpupool_id", ctypes.c_uint32),
        ("emulation_flags", ctypes.c_uint32),
        ("misc_flags", ctypes.c_uint32),
    ]

assert ctypes.sizeof(CreateDomain) == 64

class DomainInfo(ctypes.Structure):
    """Start of struct xen_domctl_getdomaininfo, followed by enough room for the rest of it."""

    _fields_ = [
        ("domain", ctypes.c_uint16),
        ("pad1", ctypes.c_uint16),
        ("flags", ctypes.c_uint32),
        ("tot_pages", ctypes.c_uint64),
        ("rest", ctypes.c_uint8 * 1024),
    ]

def load(name: str) -> ctypes.CDLL:
    path = ctypes.util.find_library(name)
    if path is None:
        raise RuntimeError("lib%s not found" % name)
    return ctypes.CDLL(path, use_errno=True)

class Xen:
    def __init__(self) -> None:
        self.xc = load("xenctrl")
        self.fm = load("xenforeignmemory")
        self.xc.xc_interface_open.restype = ctypes.c_void_p
        self.xc.xc_interface_open.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
        self.fm.xenforeignmemory_open.restype = ctypes.c_void_p
        self.fm.xenforeignmemory_open.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        self.fm.xenforeignmemory_map.restype = ctypes.c_void_p
        self.fm.xenforeignmemory_map.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_size_t,
                                                 ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int)]
        self.fm.xenforeignmemory_unmap.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
        for fn, args in (
            ("xc_domain_create", [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(CreateDomain)]),
            ("xc_domain_max_vcpus", [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint]),
            ("xc_domain_setmaxmem", [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint64]),
            ("xc_domain_add_to_physmap", [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint, ctypes.c_ulong,
                                          ctypes.c_ulong]),
            ("xc_domain_decrease_reservation_exact", [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_ulong,
                                                      ctypes.c_uint, ctypes.POINTER(ctypes.c_ulong)]),
            ("xc_domain_shutdown", [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int]),
            ("xc_domain_soft_reset", [ctypes.c_void_p, ctypes.c_uint32]),
            ("xc_domain_getinfolist", [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint,
                                       ctypes.POINTER(DomainInfo)]),
            ("xc_domain_destroy", [ctypes.c_void_p, ctypes.c_uint32]),
        ):
            getattr(self.xc, fn).argtypes = args
        self.xch = self.xc.xc_interface_open(None, None, 0)
        self.fmem = self.fm.xenforeignmemory_open(None, 0)
        if not self.xch or not self.fmem:
            raise RuntimeError("cannot open the Xen interfaces: %s" % os.strerror(ctypes.get_errno()))

    def call(self, fn: str, *args: object) -> int:
        ret = getattr(self.xc, fn)(self.xch, *args)
        if ret < 0:
            err = ctypes.get_errno()
            raise OSError(err, "%s: %s" % (fn, os.strerror(err)))
        return ret

    def create_hvm_domain(self) -> int:
        for flags in (XEN_DOMCTL_CDF_hvm | XEN_DOMCTL_CDF_hap, XEN_DOMCTL_CDF_hvm):  # shadow if no HAP (nested)
            config = CreateDomain(handle=(ctypes.c_uint8 * 16)(*uuid.uuid4().bytes), flags=flags, max_vcpus=1,
                                  max_evtchn_port=1023, max_grant_frames=4, max_maptrack_frames=0, grant_opts=1,
                                  emulation_flags=XEN_X86_EMU_LAPIC)
            domid = ctypes.c_uint32(0)
            try:
                self.call("xc_domain_create", ctypes.byref(domid), ctypes.byref(config))
            except OSError as e:
                if flags & XEN_DOMCTL_CDF_hap:
                    INFO.append("creating a HAP domain failed (%s), trying shadow paging" % e)
                    continue
                raise
            INFO.append({"domid": domid.value, "hap": bool(flags & XEN_DOMCTL_CDF_hap)})
            return domid.value
        raise AssertionError("unreachable")

    def info(self, domid: int) -> DomainInfo:
        info = DomainInfo()
        n = self.call("xc_domain_getinfolist", domid, 1, ctypes.byref(info))
        if n != 1 or info.domain != domid:
            raise RuntimeError("domain %d is gone" % domid)
        return info

    def with_page(self, domid: int, gfn: int, write_token: bool = False) -> bytes:
        """Map `gfn` of the domain, optionally write TOKEN at TOKEN_OFFSET, and return the bytes there."""
        pfn = ctypes.c_ulong(gfn)
        err = ctypes.c_int(0)
        addr = self.fm.xenforeignmemory_map(self.fmem, domid, mmap.PROT_READ | mmap.PROT_WRITE, 1,
                                            ctypes.byref(pfn), ctypes.byref(err))
        if not addr or err.value:
            raise OSError(ctypes.get_errno(), "cannot map gfn %#x of d%d (err %d)" % (gfn, domid, err.value))
        try:
            if write_token:
                ctypes.memmove(addr + TOKEN_OFFSET, TOKEN, len(TOKEN))
            return ctypes.string_at(addr + TOKEN_OFFSET, len(TOKEN))
        finally:
            self.fm.xenforeignmemory_unmap(self.fmem, addr, 1)

def xen_pages(domid: int) -> Dict[str, Tuple[str, str]]:
    """Count and type info of the domain's Xen heap pages, by MFN, from the 'q' debug key dump."""
    subprocess.check_call(["xl", "debug-keys", "q"])
    log = subprocess.check_output(["xl", "dmesg"], universal_newlines=True)
    start = log.rfind("Memory pages belonging to domain %d:" % domid)
    if start < 0:
        raise RuntimeError("no page dump for d%d in 'xl dmesg' after 'xl debug-keys q': inconclusive" % domid)
    end = log.find("NODE affinity for domain %d" % domid, start)
    block = log[start:end if end >= 0 else len(log)]
    return {m.group(1): (m.group(2), m.group(3))
            for m in re.finditer(r"XenPage (\S+): caf=(\S+), taf=(\S+)", block)}

def shutdown_for_soft_reset(xen: Xen, domid: int, what: str) -> None:
    xen.call("xc_domain_shutdown", domid, SHUTDOWN_soft_reset)
    flags = xen.info(domid).flags
    if not flags & XEN_DOMINF_shutdown or (flags >> XEN_DOMINF_SHUTDOWN_SHIFT) & 0xff != SHUTDOWN_soft_reset:
        raise RuntimeError("%s: d%d not shut down for soft reset after remote shutdown (flags %#x)"
                           % (what, domid, flags))

def soft_reset(xen: Xen, domid: int, what: str) -> None:
    shutdown_for_soft_reset(xen, domid, what)
    try:
        xen.call("xc_domain_soft_reset", domid)
    except OSError as e:
        FAILURES.append("%s: soft reset failed: %s" % (what, e))
    info = xen.info(domid)
    INFO.append({"step": what, "flags": "%#x" % info.flags, "tot_pages": info.tot_pages})
    if info.flags & (XEN_DOMINF_dying | XEN_DOMINF_shutdown):
        FAILURES.append("%s: d%d is dying or shut down after soft reset (flags %#x, shutdown code %d)"
                        % (what, domid, info.flags, (info.flags >> XEN_DOMINF_SHUTDOWN_SHIFT) & 0xff))

def check_pages(domid: int, what: str, expected: Dict[str, Tuple[str, str]]) -> None:
    pages = xen_pages(domid)
    if pages != expected:
        FAILURES.append("%s: Xen heap page counts changed: expected %s, got %s" % (what, expected, pages))

def setup(xen: Xen, domid: int) -> None:
    if not xen.info(domid).flags & XEN_DOMINF_hvm_guest:
        raise RuntimeError("d%d is not an HVM domain" % domid)
    xen.call("xc_domain_max_vcpus", domid, 1)
    # Room for the page that replaces shared_info in the p2m
    xen.call("xc_domain_setmaxmem", domid, 1024)

def map_shared_info(xen: Xen, domid: int) -> None:
    xen.call("xc_domain_add_to_physmap", domid, XENMAPSPACE_shared_info, 0, SHINFO_GFN)
    xen.with_page(domid, SHINFO_GFN, write_token=True)
    if xen.with_page(domid, SHINFO_GFN) != TOKEN:
        raise RuntimeError("cannot write to the shared_info page through gfn %#x" % SHINFO_GFN)

def cmd_regression(xen: Xen, domid: int) -> None:
    setup(xen, domid)
    unmapped = xen_pages(domid)
    INFO.append({"xen_pages": unmapped})
    if len(unmapped) < 1:
        raise RuntimeError("no XenPage found for d%d in the 'q' dump: inconclusive" % domid)

    map_shared_info(xen, domid)
    mapped = xen_pages(domid)

    # 1. shared_info mapped: replaced in the p2m by a new page
    soft_reset(xen, domid, "reset with shared_info mapped")
    if xen.with_page(domid, SHINFO_GFN) == TOKEN:
        FAILURES.append("gfn %#x still maps shared_info after soft reset" % SHINFO_GFN)
    check_pages(domid, "after 1st soft reset", unmapped)

    # 2. shared_info not mapped anymore: nothing to replace
    soft_reset(xen, domid, "reset with shared_info unmapped")
    check_pages(domid, "after 2nd soft reset", unmapped)

    # 3. map it again: still the same page, then replace it again
    xen.call("xc_domain_add_to_physmap", domid, XENMAPSPACE_shared_info, 0, SHINFO_GFN)
    if xen.with_page(domid, SHINFO_GFN) != TOKEN:
        FAILURES.append("shared_info is not the same page after soft resets")
    check_pages(domid, "shared_info mapped again", mapped)
    soft_reset(xen, domid, "reset with shared_info mapped again")
    if xen.with_page(domid, SHINFO_GFN) == TOKEN:
        FAILURES.append("gfn %#x still maps shared_info after 3rd soft reset" % SHINFO_GFN)
    check_pages(domid, "after 3rd soft reset", unmapped)

def cmd_xsa_548(xen: Xen, domid: int) -> None:
    setup(xen, domid)
    map_shared_info(xen, domid)

    # Drop the allocation reference of shared_info: its reference count goes to 0
    gfn = ctypes.c_ulong(SHINFO_GFN)
    try:
        xen.call("xc_domain_decrease_reservation_exact", domid, 1, 0, ctypes.byref(gfn))
    except OSError as e:
        FAILURES.append("cannot release the shared_info frame (%s): inconclusive" % e)
        return
    try:
        xen.with_page(domid, SHINFO_GFN)
        FAILURES.append("gfn %#x is still mapped after decrease_reservation: inconclusive" % SHINFO_GFN)
        return
    except OSError:
        pass

    what = "reset with shared_info released"
    shutdown_for_soft_reset(xen, domid, what)
    try:
        xen.call("xc_domain_soft_reset", domid)
        err = 0
    except OSError as e:
        err = e.errno or -1
    info = xen.info(domid)
    INFO.append({"step": what, "errno": err, "flags": "%#x" % info.flags})
    if err == 0:
        FAILURES.append("soft reset succeeded on a shared_info page with no reference left: vulnerable to XSA-548 "
                        "(the reference count of shared_info underflowed, reboot this host)")
    elif err != EILSEQ:
        FAILURES.append("soft reset failed with %s, expected %s" % (os.strerror(err), os.strerror(EILSEQ)))
    elif not info.flags & XEN_DOMINF_shutdown:
        FAILURES.append("d%d was resumed after a failed soft reset (flags %#x)" % (domid, info.flags))

COMMANDS = {
    "regression": cmd_regression,
    "xsa-548": cmd_xsa_548,
}  # type: Dict[str, Callable[[Xen, int], None]]

def main() -> None:
    command = COMMANDS[sys.argv[1]]
    xen = None
    domid = None
    try:
        xen = Xen()
        domid = xen.create_hvm_domain()
        command(xen, domid)
    except Exception as e:
        FAILURES.append("raised %r" % e)
    finally:
        if xen is not None and domid is not None:
            try:
                xen.call("xc_domain_destroy", domid)
            except Exception as e:
                FAILURES.append("cannot destroy d%d: %r" % (domid, e))
    print(json.dumps({"failures": FAILURES, "info": INFO}))

if __name__ == "__main__":
    main()
