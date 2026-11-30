#
# SPDX-License-Identifier: BSD-3-Clause
#
"""
Crash test rig.

VolatileVolume models a drive with a volatile write cache: a write completed
to OCF is only durable after a flush completed. GuardedRam is a cache device
whose content can be copied atomically between two I/Os. Rig runs a cache
over them and power cuts it: quiesce, copy the cache device, drop every core
write not covered by a completed core flush, load the cache again.
"""

import gc
import threading
import time
from ctypes import CDLL, cast, c_void_p, memmove, memset, string_at

import pytest

from pyocf.ocf import OcfLib
from pyocf.types.cache import Cache, CacheMode, CacheLineSize, CleaningPolicy
from pyocf.types.core import Core
from pyocf.types.data import Data
from pyocf.types.io import Io, IoDir, Sync
from pyocf.types.volume import Volume, RamVolume
from pyocf.types.volume_core import CoreVolume
from pyocf.types.shared import OcfErrorCode
from pyocf.utils import Size

BLK = 4096
ZERO = bytes(BLK)

lib = OcfLib.getInstance()
libc = CDLL(None)


def pattern(seq, blk):
    """Self-identifying 4k block content"""
    return (b"%08x%08x" % (seq, blk)) * (BLK // 16)


def log_out(capfd):
    """OCF log so far; ENV_WARN is a bare printf, flush libc's buffer first"""
    libc.fflush(None)
    return capfd.readouterr().out


def wait_until(cond, what="condition", timeout=10):
    """Wait for asynchronous OCF activity, e.g. a request reaching a held drive"""
    deadline = time.time() + timeout
    while not cond():
        assert time.time() < deadline, "timeout waiting for %s" % what
        time.sleep(0.001)


def quiesce(*devices, rounds=4, timeout=10):
    """
    Wait until the devices saw no I/O for a while. Requests keep running for
    a while after they were acknowledged (e.g. error handling), and a crash
    image taken meanwhile would show a request half way through.
    """
    deadline = time.time() + timeout
    stable, last = 0, None
    while stable < rounds:
        cur = [d.activity() for d in devices]
        stable = stable + 1 if cur == last else 0
        last = cur
        assert time.time() < deadline, "OCF does not quiesce"
        time.sleep(0.01)


class VolatileVolume(Volume):
    """
    Drive with a volatile write cache.

    durable - what survives a power cut
    pending - completed (acknowledged) writes not yet covered by a flush
    A flush covers writes completed before it ARRIVED at the drive; writes
    completing while it is in flight stay pending. Held writes are not
    completed and therefore not visible to reads or flushes.
    A write carrying the fua_flag bit (0: none) is durable when it completes.
    """

    fua_flag = 0

    def __init__(self, size_bytes, uuid=None):
        super().__init__(uuid)
        self.size = size_bytes
        self.durable = bytearray(size_bytes)
        self.pending = []  # (id, op, fua), op: ("w", addr, bytes) | ("z", addr, nbytes)
        self.next_id = 1
        self.trace = []  # drive level events, for failure reports
        self.lock = threading.RLock()

        self.hold_write = None  # predicate (kind, addr, nbytes) -> bool
        self.fail_write = None  # predicate (kind, addr, nbytes) -> bool
        self.hold_flush = False
        self.held = []  # [(token, op, fua)]
        self.held_flushes = []  # [(token, batch, fail)]
        self.fail_flushes = 0
        self.flush_arrived = 0
        self.flush_completed = 0
        self.writes_completed = 0

    def get_length(self):
        return self.size

    def get_max_io_size(self):
        return Size.from_KiB(128)

    def activity(self):
        return (self.writes_completed, self.flush_arrived, self.flush_completed)

    @staticmethod
    def apply(buf, op):
        kind, addr, arg = op
        if kind == "w":
            buf[addr:addr + len(arg)] = arg
        else:
            buf[addr:addr + arg] = bytes(arg)

    @classmethod
    def replay(cls, durable, pending, rng):
        """
        Content after a power cut in which a random subset of pending survived.
        FUA writes always survive; replaying in order keeps an older write
        from landing over a newer FUA one.
        """
        buf = bytearray(durable)
        for entry in pending:
            if entry[2] or rng.random() < 0.5:
                cls.apply(buf, entry[1])
        return buf

    def view(self, addr, nbytes):
        """Read path: durable overlaid with completed pending writes"""
        with self.lock:
            buf = bytearray(self.durable[addr:addr + nbytes])
            for entry in self.pending:
                kind, a, arg = entry[1]
                n = len(arg) if kind == "w" else arg
                lo, hi = max(a, addr), min(a + n, addr + nbytes)
                if lo >= hi:
                    continue
                if kind == "w":
                    buf[lo - addr:hi - addr] = arg[lo - a:hi - a]
                else:
                    buf[lo - addr:hi - addr] = bytes(hi - lo)
            return bytes(buf)

    # forward ops
    def do_forward_io(self, token, rw, addr, nbytes, offset):
        data_ptr = cast(lib.ocf_forward_get_data(token), c_void_p)
        data = Data.get_instance(data_ptr.value).handle.value + offset
        if rw == IoDir.READ:
            memmove(data, self.view(addr, nbytes), nbytes)
            Io.forward_end(token, 0)
            return

        fua = bool(self.fua_flag & lib.ocf_forward_get_flags(token))
        self._write_or_hold(token, ("w", addr, string_at(data, nbytes)), fua)

    def do_forward_discard(self, token, addr, nbytes):
        self._write_or_hold(token, ("z", addr, nbytes))

    def _write_or_hold(self, token, op, fua=False):
        kind, addr, arg = op
        nbytes = len(arg) if kind == "w" else arg
        if self.fail_write and self.fail_write(kind, addr, nbytes):
            Io.forward_end(token, -OcfErrorCode.OCF_ERR_IO)
            return
        with self.lock:
            if self.hold_write and self.hold_write(kind, addr, nbytes):
                self.held.append((token, op, fua))
                return
        self._complete_write(token, op, fua)

    def _complete_write(self, token, op, fua=False):
        with self.lock:
            self.pending.append((self.next_id, op, fua))
            if fua:  # also stays pending, so a later flush keeps the write order
                self.apply(self.durable, op)
            self.trace.append("drive: write id %d %s addr %d completed"
                              % (self.next_id, op[0], op[1]))
            self.next_id += 1
            self.writes_completed += 1
        Io.forward_end(token, 0)

    def release_writes(self, count=None):
        """Complete held writes (all, or the oldest count)"""
        while True:
            with self.lock:
                if not self.held or count == 0:
                    return
                token, op, fua = self.held.pop(0)
                if count is not None:
                    count -= 1
            self._complete_write(token, op, fua)

    def do_forward_flush(self, token):
        with self.lock:
            self.flush_arrived += 1
            batch = self.next_id - 1  # covers writes completed up to now
            self.trace.append("drive: flush arrived, covers ids <= %d" % batch)
            fail = self.fail_flushes > 0
            if fail:
                self.fail_flushes -= 1
            if self.hold_flush:
                self.held_flushes.append((token, batch, fail))
                return
        self._complete_flush(token, batch, fail)

    def _complete_flush(self, token, batch, fail):
        with self.lock:
            if not fail:
                for entry in self.pending:
                    if entry[0] <= batch:
                        self.apply(self.durable, entry[1])
                self.pending = [e for e in self.pending if e[0] > batch]
                self.flush_completed += 1
                self.trace.append("drive: flush covering <= %d completed" % batch)
        Io.forward_end(token, -OcfErrorCode.OCF_ERR_IO if fail else 0)

    def release_flushes(self, count=None):
        while True:
            with self.lock:
                if not self.held_flushes or count == 0:
                    return
                token, batch, fail = self.held_flushes.pop(0)
                if count is not None:
                    count -= 1
            self._complete_flush(token, batch, fail)

    def make_durable(self):
        """As if a flush completed now"""
        with self.lock:
            for entry in self.pending:
                self.apply(self.durable, entry[1])
            self.pending = []

    def release_all(self):
        self.hold_write = None
        self.hold_flush = False
        self.release_writes()
        self.release_flushes()


class VolatileCache(VolatileVolume):
    """Cache device with a volatile write cache"""

    def snapshot(self):
        """Content after a power cut now"""
        with self.lock:
            return bytes(self.durable)


class GuardedRam(RamVolume):
    """
    Cache device whose content can be copied between two I/Os: every I/O is
    atomic with respect to a crash image, as on a real device.
    """

    def __init__(self, size, uuid=None):
        super().__init__(size, uuid)
        self.io_lock = threading.Lock()
        self.io_count = 0
        self.fail_write = None  # predicate (addr, nbytes) -> bool

    def activity(self):
        return self.io_count

    def do_forward_io(self, token, rw, addr, nbytes, offset):
        try:
            with self.io_lock:
                self.io_count += 1
                if rw == IoDir.WRITE and self.fail_write and self.fail_write(addr, nbytes):
                    raise IOError("injected write error")
                if rw == IoDir.WRITE:
                    src_ptr = cast(lib.ocf_forward_get_data(token), c_void_p)
                    src = Data.get_instance(src_ptr.value).handle.value + offset
                    dst = self.data_ptr + addr
                else:
                    dst_ptr = cast(lib.ocf_forward_get_data(token), c_void_p)
                    dst = Data.get_instance(dst_ptr.value).handle.value + offset
                    src = self.data_ptr + addr
                memmove(dst, src, nbytes)
        except Exception:  # noqa
            Io.forward_end(token, -OcfErrorCode.OCF_ERR_IO)
            return
        Io.forward_end(token, 0)

    def do_forward_discard(self, token, addr, nbytes):
        with self.io_lock:
            memset(self.data_ptr + addr, 0, nbytes)
        Io.forward_end(token, 0)

    def snapshot(self):
        with self.io_lock:
            return string_at(self.data_ptr, int(self.size))


class Rig:
    """Cache (cleaner off) over VolatileVolume cores, with a power cut"""

    CACHE_SIZE = Size.from_MiB(40)
    CORE_BLOCKS = 1024
    cache_dev_type = GuardedRam  # or VolatileCache
    fua_flag = 0  # I/O flag bit the volatile devices treat as FUA
    n = 0

    def __init__(self, ctx, mode=CacheMode.WB, ncores=1, cls1=None,
                 line_size=CacheLineSize.DEFAULT):
        Rig.n += 1
        self.ctx = ctx
        for t in (VolatileVolume, self.cache_dev_type):
            if t not in ctx.ocf_volume_type:
                ctx.register_volume_type(t)
        self.cache_ram = self.cache_dev_type(self.CACHE_SIZE)
        self.cache_ram.fua_flag = self.fua_flag
        self.uuids = ["rig-%d-%d" % (Rig.n, i) for i in range(ncores)]
        self.drives = [VolatileVolume(self.CORE_BLOCKS * BLK, uuid=u) for u in self.uuids]
        for d in self.drives:
            d.fua_flag = self.fua_flag
        self.cache = Cache.start_on_device(self.cache_ram, cache_mode=mode,
                                           cache_line_size=line_size)
        self.cache.set_cleaning_policy(CleaningPolicy.NOP)
        self.cores, self.vols = [], []
        for i, d in enumerate(self.drives):
            c = Core.using_device(d, name="core%d" % i)
            self.cache.add_core(c)
            v = CoreVolume(c)
            v.open()
            self.cores.append(c)
            self.vols.append(v)
        if cls1 is not None:
            self.set_class(1, cls1)
        self.queue = self.cache.get_default_queue()
        self.seq = 0
        self.last_err = 0

    def set_class(self, cid, mode):
        self.cache.configure_partition(part_id=cid, name="class%d" % cid, max_size=100,
                                       priority=1, cache_mode=mode)

    def write(self, blk, nblk=1, core=0, io_class=0, flags=0):
        """Returns the content written: one block, or a list for nblk > 1"""
        self.seq += 1
        vals = [pattern(self.seq, b) for b in range(blk, blk + nblk)]
        data = Data.from_bytes(b"".join(vals))
        io = self.vols[core].new_io(self.queue, blk * BLK, nblk * BLK, IoDir.WRITE, io_class,
                                    flags)
        io.set_data(data)
        self.last_err = Sync(io).submit().results["err"]
        return vals[0] if nblk == 1 else vals

    def bflush(self, core=0):
        """Flush issued by the user of the block device"""
        io = self.vols[core].new_io(self.queue, 0, 0, IoDir.WRITE, 0, 0)
        err = Sync(io).submit_flush().results["err"]
        assert err == 0, err

    def read(self, blk, core=0):
        return self.vols[core].read_sync(self.queue, blk * BLK, BLK)

    def dirty_lines(self, core=0):
        return self.cores[core].get_stats()["usage"]["dirty"]["value"]

    def persist_metadata(self, back=CacheMode.WT):
        """Cache is in WT mode unless back says otherwise.

        Metadata changes made in RAM only (e.g. by error handling) reach the
        cache device with the next metadata flush of the same page: a WB write
        to a neighbouring line (block 16) forces one.
        """
        self.cache.change_cache_mode(CacheMode.WB)
        self.write(16)
        self.cache.change_cache_mode(back)

    def crash(self, clean_stop=False):
        """
        Quiesce, power cut, reload. With clean_stop the cache is stopped
        first, so the cache device holds the metadata saved by the stop.
        """
        self.cache.settle()
        quiesce(self.cache_ram, *self.drives)
        self.cache.settle()
        for d in self.drives:
            d.release_all()
        for v in self.vols:
            v.close()
        if clean_stop:
            self.cache.stop()
        cache_bytes = self.cache_ram.snapshot()
        durables = [bytes(d.durable) for d in self.drives]
        if not clean_stop:
            self.cache.stop()
        for u in self.uuids:
            VolatileVolume._uuid_.pop(u, None)
        self.cache = self.vols = self.cores = self.drives = self.cache_ram = None
        gc.collect()
        ram = RamVolume(self.CACHE_SIZE)
        memmove(ram.data, cache_bytes, len(cache_bytes))
        self.drives = [VolatileVolume(self.CORE_BLOCKS * BLK, uuid=u) for u in self.uuids]
        for d, b in zip(self.drives, durables):
            d.durable = bytearray(b)
            d.fua_flag = self.fua_flag
        self.cache = Cache.load_from_device(ram)
        self.queue = self.cache.get_default_queue()
        self.vols = []
        for i in range(len(self.drives)):
            v = CoreVolume(self.cache.get_core_by_name("core%d" % i))
            v.open()
            self.vols.append(v)
        self.ram = ram

    def finish(self):
        for v in self.vols:
            v.close()
        self.cache.stop()


def check_after_crash(r, blk, last_flushed, newer, older=ZERO, core=0):
    """The block reads its last flushed content or a newer one"""
    got = r.read(blk, core)
    if got == last_flushed or (newer is not None and got == newer):
        return
    what = "older (stale)" if got == older else "unexpected"
    pytest.fail("block %d after crash: %s content %r" % (blk, what, got[:16]))
