#
# Copyright (C) 2026 Jiaxing Hu
# SPDX-License-Identifier: GPL-3.0-or-later

"""macOS system statistics for the samplers in .samples

The data comes from Mach host statistics, sysctl, IOKit and getfsstat() via
ctypes instead of /proc.  Nothing here spawns processes, so sampling stays
cheap at short intervals.
"""

import ctypes
import ctypes.util
import logging
import os
import socket
import struct
from typing import Dict, Iterator, Optional, Tuple

logger = logging.getLogger(__name__)

libc = ctypes.CDLL(ctypes.util.find_library('c') or '/usr/lib/libSystem.dylib', use_errno=True)

kern_return_t = ctypes.c_int
mach_port_t = ctypes.c_uint32
natural_t = ctypes.c_uint32

libc.mach_host_self.restype = mach_port_t
libc.mach_host_self.argtypes = ()
libc.host_processor_info.restype = kern_return_t
libc.host_processor_info.argtypes = (mach_port_t, ctypes.c_int, ctypes.POINTER(natural_t),
                                     ctypes.POINTER(ctypes.POINTER(ctypes.c_int)), ctypes.POINTER(natural_t))
libc.host_statistics64.restype = kern_return_t
libc.host_statistics64.argtypes = (mach_port_t, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(natural_t))
libc.vm_deallocate.restype = kern_return_t
libc.vm_deallocate.argtypes = (mach_port_t, ctypes.c_size_t, ctypes.c_size_t)
libc.sysctl.restype = ctypes.c_int
libc.sysctl.argtypes = (ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                        ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t)
libc.sysctlbyname.restype = ctypes.c_int
libc.sysctlbyname.argtypes = (ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                              ctypes.c_void_p, ctypes.c_size_t)

HOST = libc.mach_host_self()
TASK = mach_port_t.in_dll(libc, 'mach_task_self_').value
PAGE_SIZE = os.sysconf('SC_PAGE_SIZE')
CLK_TCK = os.sysconf('SC_CLK_TCK') or 100
MS_PER_TICK = 1000 / CLK_TCK

PROCESSOR_CPU_LOAD_INFO = 2
CPU_STATE_USER, CPU_STATE_SYSTEM, CPU_STATE_IDLE, CPU_STATE_NICE = range(4)
HOST_VM_INFO64 = 4


def sysctl_raw(mib: 'list[int]') -> bytes:
    name = (ctypes.c_int * len(mib))(*mib)
    size = ctypes.c_size_t(0)
    # the size can grow between the two calls; retry a few times
    for _ in range(5):
        if libc.sysctl(name, len(mib), None, ctypes.byref(size), None, 0) != 0:
            break
        size.value += size.value // 8 + 1024
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(name, len(mib), buf, ctypes.byref(size), None, 0) == 0:
            return buf.raw[:size.value]
        if ctypes.get_errno() != 12:  # ENOMEM: try again with a bigger buffer
            break
    err = ctypes.get_errno()
    raise OSError(err, os.strerror(err))


def sysctl_by_name(name: str, ctype: 'type[ctypes._SimpleCData] | type[ctypes.Structure]') -> 'ctypes._CData':
    value = ctype()
    size = ctypes.c_size_t(ctypes.sizeof(value))
    if libc.sysctlbyname(name.encode(), ctypes.byref(value), ctypes.byref(size), None, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return value


def cpu_load() -> 'list[tuple[int, int, int, int]]':
    """Per-CPU (user, system, idle, nice) ticks"""
    count = natural_t()
    info = ctypes.POINTER(ctypes.c_int)()
    info_count = natural_t()
    kr = libc.host_processor_info(HOST, PROCESSOR_CPU_LOAD_INFO, ctypes.byref(count),
                                  ctypes.byref(info), ctypes.byref(info_count))
    if kr != 0:
        raise OSError(f'host_processor_info() failed: {kr}')
    try:
        # the kernel reports these as unsigned, wrapping at 2³²
        return [tuple(info[cpu * 4 + state] & 0xffffffff for state in range(4))  # type: ignore[misc]
                for cpu in range(count.value)]
    finally:
        libc.vm_deallocate(TASK, ctypes.cast(info, ctypes.c_void_p).value or 0,
                           info_count.value * ctypes.sizeof(ctypes.c_int))


class vm_statistics64(ctypes.Structure):
    _fields_ = (
        ('free_count', natural_t),
        ('active_count', natural_t),
        ('inactive_count', natural_t),
        ('wire_count', natural_t),
        ('zero_fill_count', ctypes.c_uint64),
        ('reactivations', ctypes.c_uint64),
        ('pageins', ctypes.c_uint64),
        ('pageouts', ctypes.c_uint64),
        ('faults', ctypes.c_uint64),
        ('cow_faults', ctypes.c_uint64),
        ('lookups', ctypes.c_uint64),
        ('hits', ctypes.c_uint64),
        ('purges', ctypes.c_uint64),
        ('purgeable_count', natural_t),
        ('speculative_count', natural_t),
        ('decompressions', ctypes.c_uint64),
        ('compressions', ctypes.c_uint64),
        ('swapins', ctypes.c_uint64),
        ('swapouts', ctypes.c_uint64),
        ('compressor_page_count', natural_t),
        ('throttled_count', natural_t),
        ('external_page_count', natural_t),
        ('internal_page_count', natural_t),
        ('total_uncompressed_pages_in_compressor', ctypes.c_uint64),
    )


class xsw_usage(ctypes.Structure):
    _fields_ = (
        ('xsu_total', ctypes.c_uint64),
        ('xsu_avail', ctypes.c_uint64),
        ('xsu_used', ctypes.c_uint64),
        ('xsu_pagesize', ctypes.c_uint32),
        ('xsu_encrypted', ctypes.c_bool),
    )


def vm_stats() -> vm_statistics64:
    stats = vm_statistics64()
    count = natural_t(ctypes.sizeof(stats) // ctypes.sizeof(natural_t))
    kr = libc.host_statistics64(HOST, HOST_VM_INFO64, ctypes.byref(stats), ctypes.byref(count))
    if kr != 0:
        raise OSError(f'host_statistics64() failed: {kr}')
    return stats


# IOKit #############################################################################################

class IOKit:
    """Just enough IOKit and CoreFoundation to read disk statistics"""

    kCFStringEncodingUTF8 = 0x08000100
    kCFNumberSInt64Type = 4

    def __init__(self) -> None:
        self.cf = cf = ctypes.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
        self.io = io = ctypes.CDLL('/System/Library/Frameworks/IOKit.framework/IOKit')
        vp = ctypes.c_void_p

        cf.CFStringCreateWithCString.restype = vp
        cf.CFStringCreateWithCString.argtypes = (vp, ctypes.c_char_p, ctypes.c_uint32)
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFStringGetCString.argtypes = (vp, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32)
        cf.CFDictionaryGetValue.restype = vp
        cf.CFDictionaryGetValue.argtypes = (vp, vp)
        cf.CFNumberGetValue.restype = ctypes.c_bool
        cf.CFNumberGetValue.argtypes = (vp, ctypes.c_long, vp)
        cf.CFRelease.restype = None
        cf.CFRelease.argtypes = (vp,)

        io.IOServiceMatching.restype = vp
        io.IOServiceMatching.argtypes = (ctypes.c_char_p,)
        io.IOServiceGetMatchingServices.restype = kern_return_t
        io.IOServiceGetMatchingServices.argtypes = (mach_port_t, vp, ctypes.POINTER(mach_port_t))
        io.IOIteratorNext.restype = mach_port_t
        io.IOIteratorNext.argtypes = (mach_port_t,)
        io.IOObjectRelease.restype = kern_return_t
        io.IOObjectRelease.argtypes = (mach_port_t,)
        io.IORegistryEntryCreateCFProperty.restype = vp
        io.IORegistryEntryCreateCFProperty.argtypes = (mach_port_t, vp, vp, ctypes.c_uint32)
        io.IORegistryEntryGetChildEntry.restype = kern_return_t
        io.IORegistryEntryGetChildEntry.argtypes = (mach_port_t, ctypes.c_char_p, ctypes.POINTER(mach_port_t))

        self.keys = {name: self.cfstr(name) for name in ('Statistics', 'Bytes (Read)', 'Bytes (Write)', 'BSD Name')}

    def cfstr(self, text: str) -> int:
        return self.cf.CFStringCreateWithCString(None, text.encode(), self.kCFStringEncodingUTF8)

    def get_string(self, ref: int) -> Optional[str]:
        buf = ctypes.create_string_buffer(256)
        if not self.cf.CFStringGetCString(ref, buf, len(buf), self.kCFStringEncodingUTF8):
            return None
        return buf.value.decode()

    def get_number(self, dictionary: int, key: str) -> int:
        number = self.cf.CFDictionaryGetValue(dictionary, self.keys[key])
        value = ctypes.c_int64(0)
        if number:
            self.cf.CFNumberGetValue(number, self.kCFNumberSInt64Type, ctypes.byref(value))
        return value.value

    def property(self, entry: int, key: str) -> Optional[int]:
        return self.io.IORegistryEntryCreateCFProperty(entry, self.keys[key], None, 0)

    def services(self, cls: str) -> Iterator[int]:
        iterator = mach_port_t()
        # consumes the matching dictionary
        if self.io.IOServiceGetMatchingServices(0, self.io.IOServiceMatching(cls.encode()), ctypes.byref(iterator)):
            return
        try:
            while True:
                entry = self.io.IOIteratorNext(iterator)
                if not entry:
                    break
                try:
                    yield entry
                finally:
                    self.io.IOObjectRelease(entry)
        finally:
            self.io.IOObjectRelease(iterator)

    def disk_stats(self) -> Dict[str, Tuple[int, int]]:
        """BSD name of each whole disk → (bytes read, bytes written)"""
        result = {}
        for driver in self.services('IOBlockStorageDriver'):
            stats = self.property(driver, 'Statistics')
            if not stats:
                continue
            try:
                read = self.get_number(stats, 'Bytes (Read)')
                written = self.get_number(stats, 'Bytes (Write)')
            finally:
                self.cf.CFRelease(stats)

            # the IOMedia below the driver has the name
            media = mach_port_t()
            if self.io.IORegistryEntryGetChildEntry(driver, b'IOService', ctypes.byref(media)):
                continue
            try:
                name_ref = self.property(media.value, 'BSD Name')
                if not name_ref:
                    continue
                try:
                    name = self.get_string(name_ref)
                finally:
                    self.cf.CFRelease(name_ref)
            finally:
                self.io.IOObjectRelease(media.value)

            if name:
                result[name] = (read, written)
        return result


_iokit: Optional[IOKit] = None


def disk_stats() -> Dict[str, Tuple[int, int]]:
    global _iokit
    if _iokit is None:
        _iokit = IOKit()
    return _iokit.disk_stats()


# Network: sysctl NET_RT_IFLIST2 gives 64-bit counters ##########################################

CTL_NET, PF_ROUTE, NET_RT_IFLIST2, RTM_IFINFO2 = 4, 17, 6, 0x12
# struct if_msghdr2: msglen, version, type, addrs, flags, index, (pad), 4 ints, then struct if_data64
IF_MSGHDR2 = struct.Struct('=HBBiiH2xiiii')
# struct if_data64: 8 u_char, mtu, metric, then baudrate, ipackets, ierrors, opackets, oerrors,
# collisions, ibytes, obytes, ...
IF_DATA64_BYTES = struct.Struct('=8xII6QQQ')


def interface_stats() -> Dict[str, Tuple[int, int]]:
    """interface name → (rx bytes, tx bytes)"""
    data = sysctl_raw([CTL_NET, PF_ROUTE, 0, 0, NET_RT_IFLIST2, 0])
    result = {}
    offset = 0
    while offset + IF_MSGHDR2.size <= len(data):
        msglen, _version, msgtype, _addrs, _flags, index, *_ = IF_MSGHDR2.unpack_from(data, offset)
        if msglen == 0:
            break
        if msgtype == RTM_IFINFO2:
            *_, ibytes, obytes = IF_DATA64_BYTES.unpack_from(data, offset + IF_MSGHDR2.size)
            try:
                result[socket.if_indextoname(index)] = (ibytes, obytes)
            except OSError:
                pass  # interface just went away
        offset += msglen
    return result


# Mounts: getfsstat() ################################################################################

MNT_NOWAIT = 2
MNT_DONTBROWSE = 0x00100000
MFSTYPENAMELEN = 16
MAXPATHLEN = 1024


class statfs(ctypes.Structure):
    _fields_ = (
        ('f_bsize', ctypes.c_uint32),
        ('f_iosize', ctypes.c_int32),
        ('f_blocks', ctypes.c_uint64),
        ('f_bfree', ctypes.c_uint64),
        ('f_bavail', ctypes.c_uint64),
        ('f_files', ctypes.c_uint64),
        ('f_ffree', ctypes.c_uint64),
        ('f_fsid', ctypes.c_int32 * 2),
        ('f_owner', ctypes.c_uint32),
        ('f_type', ctypes.c_uint32),
        ('f_flags', ctypes.c_uint32),
        ('f_fssubtype', ctypes.c_uint32),
        ('f_fstypename', ctypes.c_char * MFSTYPENAMELEN),
        ('f_mntonname', ctypes.c_char * MAXPATHLEN),
        ('f_mntfromname', ctypes.c_char * MAXPATHLEN),
        ('f_flags_ext', ctypes.c_uint32),
        ('f_reserved', ctypes.c_uint32 * 7),
    )


# x86_64 still has the old 32-bit inode ABI under the plain name
_getfsstat = getattr(libc, 'getfsstat$INODE64', None) or libc.getfsstat
_getfsstat.restype = ctypes.c_int
_getfsstat.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_int)


def mounts() -> 'list[statfs]':
    count = _getfsstat(None, 0, MNT_NOWAIT)
    if count < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    buf = (statfs * (count + 8))()
    count = _getfsstat(buf, ctypes.sizeof(buf), MNT_NOWAIT)
    return list(buf[:max(count, 0)])
