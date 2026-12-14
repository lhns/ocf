#
# SPDX-License-Identifier: BSD-3-Clause
#
"""
Shared read-miss lock (cache.set_shared_read_miss_lock): a read miss on clean
lines takes its line locks shared, so concurrent misses on one line read the
core in parallel. See the patch and analyses/opencas-lock-granularity (4.10).

The cache and core volumes are GateVolumes, so a test can hold core reads and
backfill writes and have several requests overlap. After each case the
invariant checker (Rig.check) verifies that all line locks are idle, no
line is mapped without a valid sector, the core's occupancy matches the
mapped lines, and the data read back equals the shadow model.
"""

import ctypes
import os
import random
import threading
import time
from ctypes import CDLL

import pytest

from pyocf.helpers import (
    cline_lock_state,
    cline_lock_waiting,
    is_block_size_4k,
    line_bits,
    lookup_cline,
    scan_lines,
)
from pyocf.types.cache import Cache, CacheMode, CacheLineSize, CleaningPolicy
from pyocf.types.core import Core
from pyocf.types.ctx import OcfCtx
from pyocf.types.data import Data
from pyocf.types.io import IoDir
from pyocf.types.logger import LogLevel, DefaultLogger
from pyocf.types.shared import OcfErrorCode, SeqCutOffPolicy
from pyocf.types.volume import RamVolume, Volume
from pyocf.types.volume_core import CoreVolume
from pyocf.types.volume_cache import CacheVolume
from pyocf.types.volume_gate import GateVolume
from pyocf.types.cvolume import CVolume
from pyocf.helpers import get_composite_volume_type_id
from pyocf.utils import Size

libc = CDLL(None)

LINE = Size.from_KiB(64).B
SEC = 512
SPL = LINE // SEC  # sectors per line
KiB = 1024
R, W = IoDir.READ, IoDir.WRITE
IO_ERR = -OcfErrorCode.OCF_ERR_IO
RD_MISS = 0x80  # lock byte flag of the shared-miss reader class (utils_alock.c)
WINDOW = 0.5    # how long a request issued inside a failure window may take

# SRL_KNOB=off runs the whole file with the knob forced off: cases that assert
# concurrency (N core reads in flight) must then fail, the rest must still pass.
CACHE_FULL = Size.from_MiB(40)  # the minimum cache size: ~70 lines
FORCE_OFF = os.environ.get("SRL_KNOB", "on") == "off"


@pytest.fixture()
def ctx(request):
    c = OcfCtx.with_defaults(DefaultLogger(LogLevel.WARN))
    for t in [RamVolume, GateVolume, CacheVolume, CoreVolume]:
        c.register_volume_type(t)
    c.register_internal_volume_type_id(CVolume, get_composite_volume_type_id())
    yield c
    c.exit()


def log_out(capfd):
    libc.fflush(None)
    return capfd.readouterr().out


def pattern(seed, first_sector, nsectors):
    """Core content: per 512 B sector, (seed, sector number) repeated"""
    return b"".join(
        (seed.to_bytes(4, "little") + s.to_bytes(4, "little")) * (SEC // 8)
        for s in range(first_sector, first_sector + nsectors)
    )


def wait_for(pred, what="condition", timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return
        time.sleep(0.002)
    raise AssertionError("timeout waiting for " + what)


class Req:
    """One asynchronous I/O through the core's exported volume"""

    def __init__(self, rig, rw, addr, nbytes, data=None, io_class=0):
        self.rig, self.rw, self.addr, self.nbytes = rig, rw, addr, nbytes
        self.err = None
        self.ev = threading.Event()
        io = rig.vol.new_io(rig.queue, addr, nbytes, rw, io_class, 0)
        self.buf = Data.from_bytes(data) if data is not None else Data(nbytes)
        io.set_data(self.buf)
        io.callback = self._cb
        self.io = io
        rig.reqs.append(self)
        io.submit()

    def _cb(self, err):
        self.err = err
        self.ev.set()

    @property
    def done(self):
        return self.ev.is_set()

    def wait(self, timeout=10.0):
        assert self.ev.wait(timeout), "request %s %d+%d did not complete" % (
            self.rw.name, self.addr, self.nbytes)
        return self

    def data(self):
        return self.buf.get_bytes()


_DATA_OFF = {}


def cache_data_offset(cache_size, cls):
    """Cache volume address of cache line 0's data, from a probe on a scratch cache"""
    key = (int(cache_size), int(cls))
    if key not in _DATA_OFF:
        r = Rig(cache_size=cache_size, cls=cls, probe=False, knob=False)
        try:
            r.sread(0, int(cls))
            wait_for(lambda: r.cache_gate.count(lambda rw, a, n: rw == W) >= 1, "backfill")
            r.settle()
            wr = [a for rw, a, n in r.cache_gate.log if rw == W]
            assert len(wr) == 1, r.cache_gate.log
            _DATA_OFF[key] = wr[0] - r.cline(0) * int(cls)
        finally:
            r.finish()
    return _DATA_OFF[key]


class Rig:
    def __init__(self, mode=CacheMode.WT, knob=True, core_size=Size.from_MiB(16),
                 cache_size=Size.from_MiB(64), seed=7, cls=CacheLineSize.LINE_64KiB, probe=True):
        if is_block_size_4k():
            pytest.skip("512 B sectors assumed")
        self.data_off = cache_data_offset(cache_size, cls) if probe else None
        self.knob = knob and not FORCE_OFF
        self.mode = mode
        self.seed = seed
        self.core_size = int(core_size)
        self.stopped = False
        self.reqs = []
        self.core_gate = GateVolume(RamVolume(core_size))
        self.cache_gate = GateVolume(RamVolume(cache_size))
        self.cache = Cache.start_on_device(self.cache_gate, cache_mode=mode, cache_line_size=cls)
        self.cache.set_cleaning_policy(CleaningPolicy.NOP)
        self.core = Core.using_device(self.core_gate)
        self.cache.add_core(self.core)
        self.core.set_seq_cut_off_policy(SeqCutOffPolicy.NEVER)
        self.cache.set_fallback_pt_error_threshold(1000000)
        self.vol = CoreVolume(self.core)
        self.vol.open()
        self.queue = self.cache.get_default_queue()
        self.cache.set_shared_read_miss_lock(self.knob)
        # shadow model of what a read through the cache must return
        self.shadow = bytearray(pattern(seed, 0, self.core_size // SEC))
        ctypes.memmove(self.core_gate.vol.data_ptr, bytes(self.shadow), self.core_size)
        self.cache_gate.reset_log()
        self.core_gate.reset_log()

    # --- plumbing
    def finish(self):
        Data.alloc_fail_hook = None
        self.cache_gate.stop_holding()
        self.core_gate.stop_holding()
        self.cache_gate.release_all()
        self.core_gate.release_all()
        if self.stopped:
            return
        self.vol.close()
        self.cache.stop()

    def read(self, addr, nbytes, io_class=0):
        return Req(self, R, addr, nbytes, io_class=io_class)

    def write(self, addr, data, io_class=0):
        self.shadow[addr:addr + len(data)] = data
        return Req(self, W, addr, len(data), data, io_class=io_class)

    def sread(self, addr, nbytes):
        r = self.read(addr, nbytes).wait()
        assert r.err == 0
        return r.data()

    def swrite(self, addr, data):
        r = self.write(addr, data).wait()
        assert r.err == 0

    def cline(self, core_line):
        return lookup_cline(self.cache, self.core, core_line)

    def counters(self):
        return self.cache.get_shared_read_miss_lock()[1]

    def core_reads(self, lo=0, hi=None):
        hi = self.core_size if hi is None else hi
        return self.core_gate.count(lambda rw, a, n: rw == R and lo <= a < hi)

    def hold_core_reads(self, pred=None):
        self.core_gate.hold_when(lambda rw, a, n: rw == R and (pred is None or pred(a, n)))

    def core_held(self, pred=None):
        return self.core_gate.held_ios(lambda rw, a, n: rw == R and (pred is None or pred(a, n)))

    def wait_core_held(self, n, pred=None, timeout=10.0):
        return self.core_gate.wait_held(
            n, lambda rw, a, nb: rw == R and (pred is None or pred(a, nb)), timeout)

    def wait_lock_waiting(self, n, timeout=10.0):
        wait_for(lambda: cline_lock_waiting(self.cache) == n,
                 "%d lock waiters (have %d)" % (n, cline_lock_waiting(self.cache)), timeout)

    def release_cores(self, order=None):
        self.core_gate.release_all(order)

    def drain(self, timeout=20.0):
        """Release everything held until all requests completed, then settle"""
        end = time.time() + timeout
        self.cache_gate.stop_holding()
        self.core_gate.stop_holding()
        while time.time() < end:
            self.core_gate.release_all()
            self.cache_gate.release_all()
            if all(r.done for r in self.reqs) and not self.core_gate.held \
                    and not self.cache_gate.held:
                break
            time.sleep(0.002)
        for r in self.reqs:
            r.wait(max(0.1, end - time.time()))
        self.settle()

    def settle(self):
        self.queue.settle()
        self.cache.settle()
        wait_for(lambda: cline_lock_waiting(self.cache) == 0, "no lock waiters")
        self.queue.settle()

    def cache_data_writes(self):
        return self.cache_gate.count(lambda rw, a, n: rw == W and a >= self.data_off)

    def hold_backfill(self):
        self.cache_gate.hold_when(lambda rw, a, n: rw == W and a >= self.data_off)

    def fail_backfill(self, pred=None):
        self.cache_gate.fail_when(
            lambda rw, a, n: rw == W and a >= self.data_off and (pred is None or pred(a, n)))

    def held_cache(self):
        return self.cache_gate.held_ios(lambda rw, a, n: rw == W and a >= self.data_off)

    def wait_cache_held(self, n, timeout=10.0):
        return self.cache_gate.wait_held(n, lambda rw, a, nb: rw == W and a >= self.data_off, timeout)

    def lines_state(self, core_line):
        """(cache line, lock byte) of a mapped core line"""
        cl = self.cline(core_line)
        return cl, (cline_lock_state(self.cache, cl) if cl >= 0 else None)

    def expect(self, req, exp_off=None):
        """A completed read returned the shadow content"""
        assert req.err == 0, "read %d+%d failed: %d" % (req.addr, req.nbytes, req.err)
        assert req.data() == bytes(self.shadow[req.addr:req.addr + req.nbytes]), \
            "read %d+%d returned wrong data" % (req.addr, req.nbytes)

    # --- invariants (run once everything completed)
    def check(self, flush=True, base_leak_ok=False, leak_lines_ok=False):
        """
        Case-end invariants; returns the scan. leak_lines_ok tolerates lines left
        mapped with no valid sector (occupancy still checked): a failed miss leaves
        its line mapped when a request waits for it, which on base OCF too is
        unmapped only by a later owner (__set_cache_line_invalid with waiters).
        """
        self.cache_gate.stop_holding()
        self.core_gate.stop_holding()
        assert not self.core_gate.held and not self.cache_gate.held
        assert all(r.done for r in self.reqs)
        self.settle()
        sc = scan_lines(self.cache, self.core)
        assert sc["busy"] == 0, "line locks left held: %r" % sc
        assert sc["waiters"] == 0, "lock waiters left: %r" % sc
        assert cline_lock_waiting(self.cache) == 0
        if not (base_leak_ok or leak_lines_ok):
            assert sc["mapped_invalid"] == 0, "line mapped with no valid sector: %r" % sc
        occ = self.core.get_stats()["usage"]["occupancy"]["value"]
        assert base_leak_ok or occ == sc["mapped_valid"] * (LINE // 4096), \
            "occupancy %d blocks != %d mapped lines" % (occ, sc["mapped_valid"])
        # shadow model, through the cache
        got = bytearray()
        for a in range(0, self.core_size, 256 * KiB):
            got += self.sread(a, min(256 * KiB, self.core_size - a))
        self.check_data(got)
        self.settle()
        if self.mode == CacheMode.WB and flush:
            self.cache.flush()
            self.settle()
        if self.mode in (CacheMode.WB,):
            assert scan_lines(self.cache, self.core)["mapped_dirty"] == 0 or not flush
        if flush or self.mode != CacheMode.WB:
            core_now = ctypes.string_at(self.core_gate.vol.data_ptr, self.core_size)
            self.check_data(core_now, "core content")
        sc = scan_lines(self.cache, self.core)
        assert sc["busy"] == 0 and sc["waiters"] == 0
        if leak_lines_ok:
            # the read-back went through every core line: a line left mapped
            # with no valid sector was refilled, not stuck
            assert sc["mapped_invalid"] == 0, "leftover line not refilled: %r" % sc
        return sc

    def check_data_range(self, addr, got):
        assert bytes(got) == bytes(self.shadow[addr:addr + len(got)]), \
            "reload read at %d differs from the model" % addr

    def check_data(self, got, what="read back"):
        got = bytes(got)
        exp = bytes(self.shadow)
        if got != exp:
            i = next(i for i in range(len(exp)) if got[i] != exp[i])
            raise AssertionError("%s differs from the model at byte %d (sector %d)" % (what, i, i // SEC))


@pytest.fixture(params=[CacheMode.WT, CacheMode.WB], ids=["wt", "wb"])
def mode(request):
    return request.param


@pytest.fixture()
def mkrig(ctx):
    rigs = []

    def make(**kw):
        r = Rig(**kw)
        rigs.append(r)
        return r

    yield make
    for r in rigs:
        r.finish()



def core_data_range(r):
    return lambda a, n: True


@pytest.fixture(params=[True, False], ids=["on", "off"])
def knob(request):
    return request.param


def unaligned_chain(n=8, size=8 * KiB, base=4 * KiB):
    """n disjoint requests of `size`, offset by 4 KiB so some straddle two lines"""
    return [(base + k * size, size) for k in range(n)]


# ---------------------------------------------------------------- case 1

def test_disjoint_misses_one_line(mkrig, mode, knob):
    r = mkrig(mode=mode, knob=knob)
    reqs_spec = unaligned_chain()
    r.hold_core_reads()
    reqs = [r.read(a, n) for a, n in reqs_spec]
    if knob:
        r.wait_core_held(len(reqs_spec))
        assert r.core_gate.max_held == len(reqs_spec)
    else:
        r.wait_core_held(1)
        r.wait_lock_waiting(len(reqs_spec) - 1)
    # drain: release one at a time, record the most that was ever in flight
    r.drain()
    for q in reqs:
        r.expect(q)
    assert r.core_gate.max_held == (len(reqs_spec) if knob else 1), r.core_gate.max_held
    assert r.core_reads() == len(reqs_spec), "one core read per request"
    c = r.counters()
    assert (c["locked"] > 0) == knob, c
    assert c["restarted"] == 0 and c["gen_skipped"] == 0
    # everything is valid now: a re-read is all hits
    before = r.core_reads()
    r.core_gate.stop_holding()
    for a, n in reqs_spec:
        r.expect(r.read(a, n).wait())
    assert r.core_reads() == before, "re-read went to the core"
    for lc in (0, 1):
        v, d = line_bits(r.cache, r.cline(lc))
        assert not any(d)
    r.check()


# ---------------------------------------------------------------- case 2

@pytest.mark.parametrize("n", [2, 5, 8])
@pytest.mark.parametrize("shape", ["same", "ragged"])
def test_overlapping_misses(mkrig, mode, n, shape):
    r = mkrig(mode=mode)
    rnd = random.Random(n)
    r.hold_core_reads()
    if shape == "same":
        spec = [(8 * KiB, 32 * KiB)] * n
    else:
        spec = []
        for _ in range(n):
            a = rnd.randrange(0, 120 * KiB // SEC) * SEC
            spec.append((a, rnd.randrange(1, 40) * SEC * 4))
    reqs = [r.read(a, nb) for a, nb in spec]
    order_seed = n
    # the lines they touch all see concurrent misses; release in random order
    if shape == "same":
        r.wait_core_held(n)            # identical sectors: every miss reads the core at once
    end = time.time() + 15
    rnd2 = random.Random(order_seed)
    while not all(q.done for q in reqs) and time.time() < end:
        held = r.core_held()
        if held:
            r.core_gate.release(rnd2.choice(held))
        else:
            time.sleep(0.002)
    for q in reqs:
        r.expect(q.wait())
    r.check()
    assert r.counters()["locked"] > 0


# ---------------------------------------------------------------- case 3

def test_write_behind_miss(mkrig, mode):
    r = mkrig(mode=mode)
    L = 3
    base = L * LINE
    r.hold_core_reads()
    m = r.read(base, 8 * KiB)
    held = r.wait_core_held(1)
    wdata = pattern(99, (base + 16 * KiB) // SEC, 8 * KiB // SEC)
    w = r.write(base + 16 * KiB, wdata)
    r.wait_lock_waiting(1)
    # the write must not reach the core or the cache while the miss holds the line
    time.sleep(0.2)
    assert r.core_gate.count(lambda rw, a, n: rw == W) == 0
    assert r.cache_data_writes() == 0
    assert not w.done
    rd = r.read(base + 16 * KiB, 8 * KiB)   # after the write: it queues behind it
    r.wait_lock_waiting(2)
    assert not rd.done
    r.core_gate.stop_holding()
    r.core_gate.release(held[0])
    m.wait(); w.wait(); rd.wait()
    r.settle()
    assert m.err == 0 and w.err == 0
    assert rd.err == 0 and rd.data() == wdata, "read after the write saw stale data"
    # the miss's backfill is the first cache data write, the write follows it
    lc = r.cline(L)
    first = [a for rw, a, nb in r.cache_gate.log if rw == W and a >= r.data_off]
    assert first[0] == r.data_off + lc * LINE + 0, first
    assert (r.data_off + lc * LINE + 16 * KiB) in first[1:], first
    r.expect(r.read(base, 8 * KiB).wait())
    r.check()


# ---------------------------------------------------------------- case 4

def test_miss_behind_write_relocks_on_dirty(mkrig):
    r = mkrig(mode=CacheMode.WB)
    base = 5 * LINE
    r.hold_backfill()                      # holds the write's cache data write
    wdata = pattern(55, (base + 32 * KiB) // SEC, 4 * KiB // SEC)
    w = r.write(base + 32 * KiB, wdata)
    r.wait_cache_held(1)
    m = r.read(base, 8 * KiB)              # miss on the same line, queued behind the write
    r.wait_lock_waiting(1)
    r.hold_core_reads()
    r.cache_gate.stop_holding()
    r.cache_gate.release_all()             # write completes, line is dirty, miss granted
    w.wait()
    # the miss now relocks exclusive, cleans the dirty sectors to the core, then reads
    held = r.wait_core_held(1)
    c = r.counters()
    assert c["restarted"] == 1, c
    # the dirty data reached the core before the miss's read went out
    assert ctypes.string_at(r.core_gate.vol.data_ptr + base + 32 * KiB, 4 * KiB) == wdata
    r.core_gate.stop_holding()
    r.core_gate.release(held[0])
    m.wait()
    r.settle()
    r.expect(m)
    assert r.read(base + 32 * KiB, 4 * KiB).wait().data() == wdata
    r.check()


def test_miss_behind_write_wb_sector_overlap(mkrig):
    """The miss covers sectors the queued write dirtied: nothing dirty is overwritten"""
    r = mkrig(mode=CacheMode.WB)
    base = 6 * LINE
    r.hold_backfill()
    wdata = pattern(56, (base + 4 * KiB) // SEC, 4 * KiB // SEC)
    w = r.write(base + 4 * KiB, wdata)
    r.wait_cache_held(1)
    m = r.read(base, 16 * KiB)
    r.wait_lock_waiting(1)
    r.cache_gate.stop_holding()
    r.cache_gate.release_all()
    w.wait(); m.wait()
    r.settle()
    assert m.err == 0
    assert m.data() == bytes(r.shadow[base:base + 16 * KiB])
    r.check()


# ---------------------------------------------------------------- case 5

def test_partial_hit_with_concurrent_miss(mkrig, mode):
    r = mkrig(mode=mode)
    base = 2 * LINE
    r.expect(r.read(base, 8 * KiB).wait())       # sectors 0..8K valid and clean
    r.settle()
    r.core_gate.reset_log()
    r.hold_core_reads()
    a = r.read(base, 32 * KiB)                   # valid + invalid sectors
    b = r.read(base + 16 * KiB, 32 * KiB)        # overlaps a, adds more
    r.wait_core_held(2)
    c = r.counters()
    assert c["locked"] >= 3
    r.drain()
    r.expect(a); r.expect(b)
    r.check()


# ---------------------------------------------------------------- case 6

@pytest.mark.parametrize("order", ["fail_first", "fail_last"])
def test_core_read_error_one_of_two(mkrig, mode, order):
    r = mkrig(mode=mode)
    base = 4 * LINE
    r.hold_core_reads()
    bad = r.read(base, 8 * KiB)
    good = r.read(base + 16 * KiB, 8 * KiB)
    hb, hg = None, None
    held = r.wait_core_held(2)
    hb = next(h for h in held if h.addr == base)
    hg = next(h for h in held if h.addr == base + 16 * KiB)
    r.core_gate.stop_holding()
    if order == "fail_first":
        r.core_gate.release(hb, error=True)
        bad.wait()
        r.core_gate.release(hg)
        good.wait()
    else:
        r.core_gate.release(hg)
        good.wait()
        # the good miss's backfill is done (the failing one still holds the cache open)
        wait_for(lambda: r.cache_data_writes() >= 1, "good miss backfill")
        r.queue.settle()
        r.core_gate.release(hb, error=True)
        bad.wait()
    r.settle()
    assert bad.err != 0
    r.expect(good)
    lc = r.cline(4)
    assert lc >= 0, "the good miss's line must stay mapped"
    valid, dirty = line_bits(r.cache, lc)
    # only the good miss's sectors are valid, and nothing is valid without data
    assert valid[:16] == [0] * 16 and valid[32:48] == [1] * 16 and not any(valid[48:])
    assert r.counters()["unmapped"] == 0
    r.check()


def test_core_read_error_sole_miss_unmaps(mkrig, mode):
    r = mkrig(mode=mode)
    base = 4 * LINE
    r.hold_core_reads()
    bad = r.read(base, 8 * KiB)
    held = r.wait_core_held(1)
    r.core_gate.stop_holding()
    r.core_gate.release(held[0], error=True)
    bad.wait()
    r.settle()
    assert bad.err != 0
    assert r.cline(4) == -1, "line with no valid sector must be unmapped"
    assert r.counters()["unmapped"] == (1 if r.knob else 0)
    sc = r.check()
    assert r.core_reads() >= 1


def test_core_read_error_both_fail(mkrig, mode):
    r = mkrig(mode=mode)
    base = 4 * LINE
    r.hold_core_reads()
    a = r.read(base, 8 * KiB)
    b = r.read(base + 16 * KiB, 8 * KiB)
    held = r.wait_core_held(2)
    r.core_gate.stop_holding()
    r.core_gate.release(held[0], error=True)
    r.core_gate.release(held[1], error=True)
    a.wait(); b.wait()
    r.settle()
    assert a.err != 0 and b.err != 0
    assert r.cline(4) == -1
    assert r.counters()["unmapped"] == 1
    r.check()


# ---------------------------------------------------------------- case 7

@pytest.mark.parametrize("order", ["a_fails_then_b_done", "b_done_then_a_fails", "a_fails_before_b_backfill"])
def test_backfill_error_vs_concurrent_backfill(mkrig, mode, order):
    r = mkrig(mode=mode)
    base = 7 * LINE
    off = 8 * KiB
    r.hold_core_reads()
    a = r.read(base + off, 16 * KiB)
    b = r.read(base + off, 16 * KiB)
    held = r.wait_core_held(2)
    ha, hb = sorted(held, key=lambda h: h.seq)
    r.core_gate.stop_holding()
    r.hold_backfill()
    if order == "a_fails_before_b_backfill":
        r.core_gate.release(ha)
        (wa,) = r.wait_cache_held(1)
        r.cache_gate.release(wa, error=True)
        r.core_gate.release(hb)
        (wb,) = r.wait_cache_held(1)
        r.cache_gate.release(wb)
    else:
        r.core_gate.release(ha)
        r.core_gate.release(hb)
        ws = sorted(r.wait_cache_held(2), key=lambda h: h.seq)
        if order == "a_fails_then_b_done":
            r.cache_gate.release(ws[0], error=True)
            r.cache_gate.release(ws[1])
        else:
            r.cache_gate.release(ws[1])
            r.cache_gate.release(ws[0], error=True)
    a.wait(); b.wait()
    r.cache_gate.stop_holding()
    r.settle()
    r.expect(a); r.expect(b)
    c = r.counters()
    lc = r.cline(7)
    if order == "a_fails_before_b_backfill":
        assert c["gen_skipped"] == 0, c
        assert lc >= 0 and all(line_bits(r.cache, lc)[0][16:48])
    elif order == "a_fails_then_b_done":
        assert c["gen_skipped"] >= 1, c
    # in the first two orders the failed write may have hit those sectors: not valid
    if order != "a_fails_before_b_backfill":
        if lc >= 0:
            assert not any(line_bits(r.cache, lc)[0][16:48])
    # later reads are correct and, when not valid, come from the core
    n0 = r.core_reads()
    r.expect(r.read(base + off, 16 * KiB).wait())
    if order != "a_fails_before_b_backfill":
        assert r.core_reads() == n0 + 1
    r.check()


# ---------------------------------------------------------------- case 8



def fill_cache(r, nlines_core):
    for l in range(nlines_core):
        r.expect(r.read(l * LINE, LINE).wait())
    r.settle()


def test_cache_full_concurrent_misses(mkrig, mode, knob, capfd):
    r = mkrig(mode=mode, knob=knob, cache_size=CACHE_FULL, core_size=Size.from_MiB(16))
    nl = r.cache.get_stats()["conf"]["size"].B // LINE
    assert 16 <= nl <= 100, nl
    fill_cache(r, 128)
    sc = scan_lines(r.cache, r.core)
    assert sc["mapped_valid"] == nl, "cache not full: %r (%d lines)" % (sc, nl)
    capfd.readouterr()
    # fresh core lines that are not cached any more
    fresh = [l for l in range(128) if r.cline(l) < 0][:6]
    N = 6
    r.hold_core_reads()
    hot = fresh[0]
    reqs = [r.read(hot * LINE + k * 8 * KiB, 8 * KiB) for k in range(N)]
    exp_in_flight = N if knob else 1
    r.wait_core_held(exp_in_flight)
    others = [r.read(l * LINE, 8 * KiB) for l in fresh[1:4]]
    r.wait_core_held(exp_in_flight + 3)
    cl, lock = r.lines_state(hot)
    assert cl >= 0
    if knob:
        assert lock == RD_MISS | N, \
            "line must be held by %d shared-miss holders, lock byte %#x" % (N, lock)
    # more evictions meanwhile must not take the held lines
    more = [r.read(l * LINE, 8 * KiB) for l in range(120, 128) if r.cline(l) < 0][:4]
    time.sleep(0.1)
    assert r.cline(hot) == cl, "eviction took a line held by a shared miss"
    r.drain()
    for q in reqs + others + more:
        r.expect(q)
    out = log_out(capfd)
    assert "Inconsistent request" not in out
    r.check()
    assert r.core_gate.max_held >= exp_in_flight + 3


# ---------------------------------------------------------------- case 9

def test_fairness_writer_between_readers(mkrig, mode):
    r = mkrig(mode=mode)
    base = 9 * LINE
    r.hold_core_reads()
    first = [r.read(base + k * 8 * KiB, 8 * KiB) for k in range(3)]
    r.wait_core_held(3)
    wdata = pattern(77, (base + 60 * KiB) // SEC, 4 * KiB // SEC)
    w = r.write(base + 60 * KiB, wdata)
    r.wait_lock_waiting(1)
    later = [r.read(base + 24 * KiB + k * 8 * KiB, 8 * KiB) for k in range(3)]
    r.wait_lock_waiting(4)
    assert len(r.core_held()) == 3, "later readers jumped the queued writer"
    assert not w.done
    for h in r.core_held():
        r.core_gate.release(h)
    for q in first:
        q.wait()
    # the writer goes first and the later readers are then granted together
    w.wait()
    assert w.err == 0
    wpos = max(i for i, e in enumerate(r.core_gate.log) if e[0] == W) if mode == CacheMode.WT else None
    # wb: the writer left the line dirty, so the later misses clean it first and
    # take it exclusive one at a time; only wt grants them together
    held2 = r.wait_core_held(3 if mode == CacheMode.WT else 1, lambda a, n: a >= base + 24 * KiB)
    if wpos is not None:
        assert all(h.seq > wpos for h in held2), "later reader reached the core before the writer"
    assert not any(q.done for q in later)
    r.drain()
    for q in first + later:
        r.expect(q)
    r.check()


# ---------------------------------------------------------------- toggle, stress

def test_knob_toggle_with_requests_in_flight(mkrig, mode):
    r = mkrig(mode=mode)
    r.hold_core_reads()
    a = [r.read(0 * LINE + k * 8 * KiB, 8 * KiB) for k in range(3)]
    r.wait_core_held(3)                         # line 0: three shared misses
    r.cache.set_shared_read_miss_lock(False)
    b = [r.read(1 * LINE + k * 8 * KiB, 8 * KiB) for k in range(3)]
    r.wait_core_held(4)                         # line 1: exclusive, one at a time
    r.cache.set_shared_read_miss_lock(True)
    c = [r.read(2 * LINE + k * 8 * KiB, 8 * KiB) for k in range(3)]
    r.wait_core_held(7)
    # a request on line 1 queued while the knob was off is granted exclusive
    r.cache.set_shared_read_miss_lock(False)
    r.drain()
    for q in a + b + c:
        r.expect(q)
    r.check()


@pytest.mark.parametrize("seed", [1, 2])
def test_random_stress(mkrig, mode, seed):
    rnd = random.Random(seed * 1000 + (1 if mode == CacheMode.WB else 0))
    r = mkrig(mode=mode, core_size=Size.from_MiB(16), cache_size=CACHE_FULL, seed=seed)
    NL = 4                                         # lines in play
    SPAN = NL * LINE
    reqs_total = 0
    for batch in range(150):
        win = rnd.randrange(0, 256 - NL) * LINE      # a fresh window: the small cache keeps missing
        writes_batch = rnd.random() < 0.4
        inject = not writes_batch and rnd.random() < 0.5
        r.core_gate.hold_when(lambda rw, a, n: rw == R and rnd.random() < 0.85)
        if rnd.random() < 0.5:
            r.hold_backfill()
        if inject:
            p_core, p_cache = 0.15, 0.15
        else:
            p_core = p_cache = 0.0
        taken = []                                  # sector ranges written this batch

        def overlaps(a, n):
            return any(a < b + m and b < a + n for b, m in taken)

        batch_reqs = []
        for _ in range(rnd.randrange(6, 14)):
            a = win + rnd.randrange(0, SPAN // (4 * KiB)) * 4 * KiB
            n = rnd.randrange(1, 9) * 4 * KiB
            n = min(n, win + SPAN - a)
            if writes_batch and rnd.random() < 0.35 and not overlaps(a, n) \
                    and not any(q.addr < a + n and a < q.addr + q.nbytes for q in batch_reqs):
                d = pattern(rnd.randrange(1, 1 << 20), a // SEC, n // SEC)
                taken.append((a, n))
                batch_reqs.append(r.write(a, d))
            elif not overlaps(a, n):
                batch_reqs.append(r.read(a, n))
        reqs_total += len(batch_reqs)
        # release in random order, some with injected errors
        end = time.time() + 30
        failed_reads = set()
        while not all(q.done for q in batch_reqs):
            assert time.time() < end, "stress batch %d hung" % batch
            held = [(r.core_gate, h) for h in r.core_held()] + \
                   [(r.cache_gate, h) for h in r.held_cache()]
            if not held:
                time.sleep(0.001)
                continue
            g, h = rnd.choice(held)
            err = rnd.random() < (p_core if g is r.core_gate else p_cache)
            if err and g is r.core_gate:
                failed_reads.add((h.addr, h.nbytes))
            g.release(h, error=err)
        r.core_gate.stop_holding()
        r.cache_gate.stop_holding()
        r.core_gate.release_all()
        r.cache_gate.release_all()
        r.settle()
        for q in batch_reqs:
            if q.rw == W:
                assert q.err == 0
            elif q.err == 0:
                r.expect(q)
            else:
                assert inject
        # Injected errors can leave a line mapped with no valid sector while
        # a request waits on it (base OCF too); occupancy and data are checked
        if batch % 50 == 49:
            r.check(flush=False, leak_lines_ok=True)
    r.check(leak_lines_ok=True)
    assert reqs_total > 300
    c = r.counters()
    print("stress counters", c)
    assert c["locked"] > 100 and c["gen_skipped"] > 0 and c["unmapped"] > 0, c
    if mode == CacheMode.WB:
        assert c["restarted"] > 0, c


# ------------------------------------------------- round 2: scribbled failed writes

def test_hit_line_not_marked_valid_after_purge(mkrig, mode):
    """
    C straddles L0 (its sectors there valid: LOOKUP_HIT, not written by C's backfill)
    and a miss on L1. A, a miss on L0 covering C's sectors plus invalid ones, has its
    backfill fail (garbage on the cache device) and purges the range. C must not
    mark its L0 sectors valid afterwards.
    """
    r = mkrig(mode=mode)
    L0, L1 = 10, 11
    b0 = L0 * LINE
    r.expect(r.read(b0 + 48 * KiB, 16 * KiB).wait())     # L0 sectors 48..64 KiB valid, clean
    r.settle()
    r.hold_core_reads()
    r.hold_backfill()
    a = r.read(b0 + 32 * KiB, 32 * KiB)                  # HIT_INVALID on L0, covers C's sectors
    (ha,) = r.wait_core_held(1)
    c = r.read(b0 + 48 * KiB, 24 * KiB)                  # L0 hit + L1 miss
    held = r.wait_core_held(2)
    hc = next(h for h in held if h.addr == b0 + 48 * KiB)
    r.core_gate.release(ha)
    (wa,) = r.wait_cache_held(1)
    r.cache_gate.release(wa, error=True)                 # scribbles, then fails: A purges
    a.wait()
    # A's purge runs on the queue after the failure: wait until C's sectors are gone
    wait_for(lambda: r.cline(L0) >= 0 and not any(line_bits(r.cache, r.cline(L0))[0][96:128]),
             "A's purge")
    r.core_gate.release(hc)
    wait_for(lambda: len(r.held_cache()) == 1 or c.done, "C backfill")
    r.cache_gate.stop_holding()
    r.cache_gate.release_all()
    c.wait()
    r.settle()
    r.core_gate.stop_holding()
    r.expect(c)
    lc = r.cline(L0)
    if lc >= 0:
        assert not any(line_bits(r.cache, lc)[0][96:128]), \
            "L0 sectors C only looked up as hits are valid over a failed write"
    r.expect(r.read(b0 + 48 * KiB, 16 * KiB).wait())
    r.check()


def _overlapping_shared_pair(r, base, off=8 * KiB, n=16 * KiB):
    """A and B: shared misses on the same sectors, core reads done, backfill writes held"""
    r.hold_core_reads()
    r.hold_backfill()
    a = r.read(base + off, n)
    b = r.read(base + off, n)
    ha, hb = sorted(r.wait_core_held(2), key=lambda h: h.seq)
    r.core_gate.release(ha)
    r.core_gate.release(hb)
    wa, wb = sorted(r.wait_cache_held(2), key=lambda h: h.seq)
    return a, b, wa, wb


@pytest.mark.parametrize("when", ["while_write_held", "after_scribble_before_completion",
                                  "after_purge"])
def test_hit_vs_failing_backfill_of_overlapping_miss(mkrig, mode, when):
    """
    A and B miss the same sectors. B's backfill completes and sets the sectors valid
    while A's cache write is still outstanding; a hit H reads them; A's write fails
    and leaves garbage on the device.

    The gate only scribbles when A's write is released, so
      while_write_held: H is issued before A's write has touched the device,
      after_scribble_before_completion: H is issued after the garbage landed but before
        OCF hears about the failure (the window a real device has during a failing write),
      after_purge: H is issued after A's failure was handled.
    In the first two, A still holds the line in the shared-miss class, so H (a hit)
    must queue behind it and complete only after A's failure was handled.
    """
    r = mkrig(mode=mode)
    base = 12 * LINE
    off, n = 8 * KiB, 16 * KiB
    a, b, wa, wb = _overlapping_shared_pair(r, base, off, n)
    r.cache_gate.release(wb)                  # B's backfill done: sectors valid
    b.wait()
    r.queue.settle()
    r.core_gate.stop_holding()
    h_holder = {}

    def issue_h():
        r.core_gate.stop_holding()
        cache_reads = r.cache_gate.count(lambda rw, ad, nb: rw == R)
        h_holder["h"] = r.read(base + off, n)
        if when != "after_purge":
            r.wait_lock_waiting(1)                # H queued behind A
        h_holder["in_window"] = h_holder["h"].ev.wait(WINDOW)
        h_holder["cache_read_in_window"] = \
            r.cache_gate.count(lambda rw, ad, nb: rw == R) > cache_reads

    if when == "while_write_held":
        issue_h()
        r.cache_gate.release(wa, error=True)
    elif when == "after_scribble_before_completion":
        r.cache_gate.release(wa, error=True, between=issue_h)
    else:
        r.cache_gate.release(wa, error=True)
        a.wait()
        # A's purge runs on the queue: wait until the sectors are gone
        def purged():
            lc = r.cline(12)
            return lc < 0 or not any(line_bits(r.cache, lc)[0][16:48])
        wait_for(purged, "A's purge")
        r.cache_gate.stop_holding()
        issue_h()
    a.wait()
    h = h_holder["h"]
    h.wait()
    r.cache_gate.stop_holding()
    r.settle()
    r.expect(a); r.expect(b)
    if when != "after_purge":
        assert not h_holder["in_window"], "H completed while A held the line"
        assert not h_holder["cache_read_in_window"], "H read the cache while A held the line"
    assert h.err == 0
    assert h.data() == bytes(r.shadow[base + off:base + off + n]), \
        "hit returned wrong data (%s)" % when
    # H waited on the line when A failed: A cannot unmap it (base parity, see check)
    r.check(leak_lines_ok=(when != "after_purge"))


# ------------------------------------------------- discard behind a shared holder

def test_discard_waits_behind_shared_miss(mkrig, mode):
    r = mkrig(mode=mode)
    base = 14 * LINE
    r.hold_core_reads()
    m1 = r.read(base, 32 * KiB)
    m2 = r.read(base + 16 * KiB, 32 * KiB)
    held = r.wait_core_held(2)
    # OCF discards only whole cache lines; the core discard (zeroing) goes first
    io = r.vol.new_io(r.queue, base, LINE, W, 0, 0)
    ev = threading.Event()
    io.callback = lambda err: (setattr(io, "derr", err), ev.set())
    io.submit_discard()
    r.wait_lock_waiting(1)
    assert not ev.is_set()
    r.core_gate.stop_holding()
    for h in held:
        r.core_gate.release(h)
    assert ev.wait(15), "discard never completed (deadlock behind the shared miss?)"
    m1.wait(); m2.wait()
    assert io.derr == 0
    r.shadow[base:base + LINE] = bytes(LINE)    # the core discard zeroes the line
    r.settle()
    assert m1.err == 0 and m2.err == 0
    r.check()


# ------------------------------------------------- writer behind two failing shared holders

def test_writer_behind_two_failed_misses(mkrig, mode):
    r = mkrig(mode=mode)
    base = 16 * LINE
    r.hold_core_reads()
    m1 = r.read(base, 8 * KiB)
    m2 = r.read(base + 16 * KiB, 8 * KiB)
    held = r.wait_core_held(2)
    wdata = pattern(88, (base + 40 * KiB) // SEC, 8 * KiB // SEC)
    w = r.write(base + 40 * KiB, wdata)
    r.wait_lock_waiting(1)
    r.core_gate.stop_holding()
    for h in held:
        r.core_gate.release(h, error=True)
    m1.wait(); m2.wait(); w.wait()
    r.settle()
    assert m1.err != 0 and m2.err != 0 and w.err == 0
    lc = r.cline(16)
    if lc >= 0:
        v, d = line_bits(r.cache, lc)
        assert any(v), "line left mapped with no valid sector"
    r.check()


# ------------------------------------------------- single-miss variant of the finding

def test_hit_vs_failing_partial_hit_backfill(mkrig, mode, knob):
    """
    One miss M covers sectors S that are already valid plus invalid ones, so its
    backfill rewrites S. M's write fails and leaves garbage; a hit H on S only,
    issued after the garbage landed and before OCF hears about the error, must not
    return it. With the knob off M holds the line exclusively and H queues behind it.
    """
    r = mkrig(mode=mode, knob=knob)
    base = 20 * LINE
    s_off, s_len = 16 * KiB, 8 * KiB
    r.expect(r.read(base + s_off, s_len).wait())     # S valid and clean
    r.settle()
    r.hold_core_reads()
    r.hold_backfill()
    m = r.read(base + 8 * KiB, 32 * KiB)             # covers S plus invalid sectors
    (hm,) = r.wait_core_held(1)
    r.core_gate.stop_holding()
    r.core_gate.release(hm)
    (wm,) = r.wait_cache_held(1)
    box = {}

    def issue_h():
        box["h"] = r.read(base + s_off, s_len)
        r.wait_lock_waiting(1)                       # queued behind M
        box["in_window"] = box["h"].ev.wait(WINDOW)

    r.cache_gate.release(wm, error=True, between=issue_h)
    m.wait()
    h = box["h"]
    h.wait()
    r.cache_gate.stop_holding()
    r.settle()
    print("knob=%s H completed inside the failure window: %s" % (knob, box["in_window"]))
    # knob off: M holds the line exclusive; on: in the shared-miss class. Either way
    # H, a hit, queues behind M
    assert not box["in_window"], "H must queue behind M"
    assert h.err == 0
    assert h.data() == bytes(r.shadow[base + s_off:base + s_off + s_len]), \
        "hit returned wrong data"
    # H waited on the line when M failed, so M cannot unmap it; H then reads it as
    # a miss in pass-through. Base OCF (3b58efcf, checked) does the same; with the
    # knob off it also skews occupancy, hence base_leak_ok there
    r.check(base_leak_ok=not knob, leak_lines_ok=True)


# ------------------------------------------------- round 3: shared-miss reader class
#
# Shared-miss holders share a line with each other but exclude plain readers
# (hits, pt): a hit never reads sectors a shared backfill may be rewriting.

def cache_reads(r):
    return r.cache_gate.count(lambda rw, a, n: rw == R and a >= r.data_off)


def hold_cache_reads(r):
    r.cache_gate.hold_when(lambda rw, a, n: rw == R and a >= r.data_off)


def wait_cache_reads_held(r, n):
    return r.cache_gate.wait_held(n, lambda rw, a, nb: rw == R and a >= r.data_off)


def partial_line(r, line, full):
    """
    A line with sectors 16..24 KiB valid: `line`, or with `full` the first core line
    not cached after filling the cache. Returns (line, base address).
    """
    if full:
        fill_cache(r, 128)
        line = next(l for l in range(128) if r.cline(l) < 0)
    base = line * LINE
    r.expect(r.read(base + 16 * KiB, 8 * KiB).wait())
    r.settle()
    if full:
        sc = scan_lines(r.cache, r.core)
        nl = r.cache.get_stats()["conf"]["size"].B // LINE
        assert sc["mapped_valid"] == nl, "cache not full: %r" % sc
    r.core_gate.reset_log()
    r.cache_gate.reset_log()
    return line, base


def full_param():
    return pytest.mark.parametrize("full", [False, True], ids=["room", "full"])


@full_param()
def test_hit_during_shared_miss_waits(mkrig, mode, full):
    """M (partial hit) holds the line; a hit H on its valid sectors queues, reads nothing"""
    r = mkrig(mode=mode, cache_size=CACHE_FULL if full else Size.from_MiB(64))
    L, base = partial_line(r, 21, full)
    r.hold_core_reads()
    m = r.read(base + 8 * KiB, 32 * KiB)
    r.wait_core_held(1)
    cl, lock = r.lines_state(L)
    assert lock == RD_MISS | 1, "%#x" % lock
    h = r.read(base + 16 * KiB, 8 * KiB)
    r.wait_lock_waiting(1)
    time.sleep(0.1)
    assert not h.done and cache_reads(r) == 0, "H read the cache while M held the line"
    r.drain()
    r.expect(m); r.expect(h)
    r.check()


@full_param()
def test_shared_miss_waits_for_hit(mkrig, mode, full):
    """A hit H holds the line (its cache read in flight); a partial-hit miss M queues"""
    r = mkrig(mode=mode, cache_size=CACHE_FULL if full else Size.from_MiB(64))
    L, base = partial_line(r, 22, full)
    hold_cache_reads(r)
    h = r.read(base + 16 * KiB, 8 * KiB)
    (hh,) = wait_cache_reads_held(r, 1)
    assert r.lines_state(L)[1] == 1
    m = r.read(base + 8 * KiB, 32 * KiB)
    r.wait_lock_waiting(1)
    time.sleep(0.1)
    assert r.core_reads() == 0 and not m.done, "M went ahead of the hit holding the line"
    r.cache_gate.stop_holding()
    r.cache_gate.release(hh)
    h.wait(); m.wait()
    r.settle()
    r.expect(h); r.expect(m)
    c = r.counters()
    assert c["locked"] >= 1 and c["restarted"] == 0, c
    r.check()


def test_hit_after_shared_miss_is_plain_hit(mkrig, mode):
    r = mkrig(mode=mode)
    L, base = partial_line(r, 23, False)
    m = r.read(base + 8 * KiB, 32 * KiB).wait()
    r.settle()
    n0 = r.core_reads()
    hold_cache_reads(r)
    hs = [r.read(base + 8 * KiB + k * 8 * KiB, 8 * KiB) for k in range(3)]
    wait_cache_reads_held(r, 3)                  # hits still share the line
    assert r.lines_state(23)[1] == 3
    r.cache_gate.stop_holding()
    r.cache_gate.release_all()
    for q in hs:
        r.expect(q.wait())
    assert r.core_reads() == n0
    r.expect(m)
    r.check()


def test_miss_does_not_join_past_queued_hit(mkrig, mode):
    """M1 holds; H (hit) queues; M2 (miss) must queue behind H, not join M1"""
    r = mkrig(mode=mode)
    _, base = partial_line(r, 24, False)
    r.hold_core_reads()
    m1 = r.read(base + 32 * KiB, 8 * KiB)
    (h1,) = r.wait_core_held(1)
    h = r.read(base + 16 * KiB, 8 * KiB)
    r.wait_lock_waiting(1)
    m2 = r.read(base + 48 * KiB, 8 * KiB)
    r.wait_lock_waiting(2)
    time.sleep(0.1)
    assert len(r.core_held()) == 1, "M2 joined past the queued hit"
    hold_cache_reads(r)
    r.core_gate.release(h1)
    m1.wait()
    (hh,) = wait_cache_reads_held(r, 1)        # H granted, reading the cache
    time.sleep(0.1)
    assert r.core_reads() == 1 and not m2.done, "M2 ran while H held the line"
    r.cache_gate.stop_holding()
    r.cache_gate.release(hh)
    h.wait()
    r.wait_core_held(1)                         # now M2
    r.drain()
    for q in (m1, h, m2):
        r.expect(q)
    r.check()


def test_writer_queued_behind_misses_blocks_hits(mkrig, mode):
    """Misses hold; W queues; a later hit queues behind W and sees W's data"""
    r = mkrig(mode=mode)
    _, base = partial_line(r, 25, False)
    r.hold_core_reads()
    ms = [r.read(base + 32 * KiB + k * 8 * KiB, 8 * KiB) for k in range(2)]
    r.wait_core_held(2)
    wdata = pattern(31, (base + 16 * KiB) // SEC, 8 * KiB // SEC)
    w = r.write(base + 16 * KiB, wdata)
    r.wait_lock_waiting(1)
    h = r.read(base + 16 * KiB, 8 * KiB)
    r.wait_lock_waiting(2)
    time.sleep(0.1)
    assert not w.done and not h.done and cache_reads(r) == 0
    r.drain()
    assert w.err == 0
    r.expect(h)
    assert h.data() == wdata
    for q in ms:
        r.expect(q)
    r.check()


def test_queued_miss_turned_full_hit_restarts(mkrig, mode):
    """
    M, a shared miss, queues behind X, an exclusive miss (knob off for X only) whose
    backfill fills all of M's sectors. Granted, M is a full hit: it must not read the
    cache in the shared-miss class. It restarts and reads as a plain hit.
    """
    r = mkrig(mode=mode)
    L = 26
    base = L * LINE
    r.expect(r.read(base + 48 * KiB, 8 * KiB).wait())   # line mapped, clean
    r.settle()
    r.core_gate.reset_log()
    r.hold_core_reads()
    r.cache.set_shared_read_miss_lock(False)
    x = r.read(base, 32 * KiB)                           # exclusive miss
    (hx,) = r.wait_core_held(1)
    r.cache.set_shared_read_miss_lock(r.knob)
    c0 = r.counters()
    m = r.read(base + 8 * KiB, 8 * KiB)                  # shared miss, queued behind X
    r.wait_lock_waiting(1)
    c1 = r.counters()
    assert c1["locked"] == c0["locked"] + (1 if r.knob else 0), (c0, c1)
    r.core_gate.stop_holding()
    r.core_gate.release(hx)
    x.wait(); m.wait()
    r.settle()
    r.expect(x); r.expect(m)
    c = r.counters()
    if r.knob:
        assert c["restarted"] == c0["restarted"] + 1, (c0, c)
    assert r.core_reads() == 1, "M read the core though X made it a hit"
    r.check()


def test_hit_vs_failing_partial_hit_backfill_core_error(mkrig, mode):
    """M's core read fails while H waits on M's line: H then reads correct data"""
    r = mkrig(mode=mode)
    _, base = partial_line(r, 27, False)
    r.hold_core_reads()
    m = r.read(base + 8 * KiB, 32 * KiB)
    (hm,) = r.wait_core_held(1)
    h = r.read(base + 16 * KiB, 8 * KiB)
    r.wait_lock_waiting(1)
    r.core_gate.stop_holding()
    r.core_gate.release(hm, error=True)
    m.wait(); h.wait()
    r.settle()
    assert m.err != 0
    r.expect(h)
    r.check(leak_lines_ok=True)


@pytest.mark.parametrize("fail", ["first", "second"])
def test_hits_wait_for_all_miss_holders(mkrig, mode, fail):
    """
    Two partial-hit misses rewrite S; one backfill fails (scribbles). Hits on S issued
    while either holds the line queue until both left, and return correct data.
    """
    r = mkrig(mode=mode)
    _, base = partial_line(r, 28, False)
    r.hold_core_reads()
    r.hold_backfill()
    a = r.read(base + 8 * KiB, 32 * KiB)
    b = r.read(base + 12 * KiB, 32 * KiB)
    held = sorted(r.wait_core_held(2), key=lambda x: x.seq)
    r.core_gate.stop_holding()
    for x in held:
        r.core_gate.release(x)
    wa, wb = sorted(r.wait_cache_held(2), key=lambda x: x.seq)
    bad, good = (wa, wb) if fail == "first" else (wb, wa)
    hits = []

    def issue():
        hits.append(r.read(base + 16 * KiB, 8 * KiB))
        r.wait_lock_waiting(len(hits))           # queued behind the miss holders

    issue()
    r.cache_gate.release(good)
    r.queue.settle()
    issue()
    r.cache_gate.release(bad, error=True, between=issue)
    a.wait(); b.wait()
    for q in hits:
        q.wait()
    r.drain()
    r.expect(a); r.expect(b)
    for q in hits:
        r.expect(q)
    r.check(leak_lines_ok=True)


def test_miss_class_count_cap(mkrig):
    """More shared misses on one line than the class count holds: the rest wait"""
    r = mkrig()
    N = 130
    r.hold_core_reads()
    reqs = [r.read(29 * LINE + 8 * KiB, 4 * KiB) for _ in range(N)]
    r.wait_core_held(126, timeout=30)
    r.wait_lock_waiting(N - 126, timeout=30)
    assert r.lines_state(29)[1] == 0xFE
    r.drain(timeout=60)
    for q in reqs:
        r.expect(q)
    r.check()


def test_hit_class_count_cap(mkrig):
    """More hits on one line than the reader count holds: the rest wait"""
    r = mkrig()
    base = 30 * LINE
    r.expect(r.read(base, 8 * KiB).wait())
    r.settle()
    N = 130
    hold_cache_reads(r)
    reqs = [r.read(base, 4 * KiB) for _ in range(N)]
    wait_cache_reads_held(r, 127)
    r.wait_lock_waiting(N - 127, timeout=30)
    assert r.lines_state(30)[1] == 0x7F
    r.cache_gate.stop_holding()
    r.cache_gate.release_all()
    for q in reqs:
        r.expect(q.wait(30))
    r.settle()
    r.check()


# ------------------------------------------------- round 4: restarts, allocation failure,
# sequential layout, cache stop, wb cleaner, caps, multi-line deadlock stress

MISS_CAP_N = 126   # shared-miss holders one line takes
HIT_CAP_N = 127    # plain readers one line takes


def hold_cache_all(r):
    """Hold every cache data I/O, reads and writes"""
    r.cache_gate.hold_when(lambda rw, a, n: a >= r.data_off)


def test_shared_miss_restarts_on_repart(mkrig, mode):
    """
    M, a shared miss, queues behind a writer W of io class 1, which moves the line to
    class 1 when it completes. M (class 0) is then granted a line in the wrong
    partition: it must restart and take the exclusive lock (which moves the line back).
    """
    r = mkrig(mode=mode)
    # class 1 writes through in both cache modes: W leaves nothing dirty, so the
    # restart below can only be the partition move
    r.cache.configure_partition(part_id=1, name="p1", max_size=100, priority=1,
                                cache_mode=CacheMode.WT)
    L = 40
    base = L * LINE
    r.expect(r.read(base, 8 * KiB).wait())               # line mapped in class 0, clean
    r.settle()
    r.core_gate.reset_log()
    r.cache_gate.reset_log()
    hold_cache_all(r)
    h = r.read(base, 4 * KiB)                            # hit: holds the line, read in flight
    (hh,) = wait_cache_reads_held(r, 1)
    wdata = pattern(41, (base + 32 * KiB) // SEC, 4 * KiB // SEC)
    w = r.write(base + 32 * KiB, wdata, io_class=1)
    r.wait_lock_waiting(1)
    r.hold_core_reads()
    c0 = r.counters()
    m = r.read(base + 16 * KiB, 8 * KiB)                 # class 0: no partition move needed yet
    r.wait_lock_waiting(2)
    assert r.counters()["locked"] == c0["locked"] + 1, "M did not take the shared lock"
    r.cache_gate.release(hh)                             # H done: W is granted
    h.wait()
    (ww,) = r.wait_cache_held(1)
    r.cache_gate.stop_holding()
    r.cache_gate.release(ww)
    w.wait()
    (hm,) = r.wait_core_held(1)                          # M restarted, reading the core
    assert not any(line_bits(r.cache, r.cline(L))[1]), "line dirty: not only the partition move"

    assert r.counters()["restarted"] == c0["restarted"] + 1, r.counters()
    assert r.lines_state(L)[1] == 0xFF, "restarted M must hold the line exclusively"
    r.core_gate.stop_holding()
    r.core_gate.release(hm)
    m.wait()
    r.settle()
    assert w.err == 0
    r.expect(h); r.expect(m)
    assert r.cache.get_partition_info(1)["_curr_size"] == 0, "line left in class 1"
    r.check()


@pytest.mark.parametrize("order", ["co_holder_first", "no_buffer_first"])
def test_backfill_without_buffer_keeps_co_holder_sectors(mkrig, mode, order):
    """
    A's backfill buffer allocation fails (req->data == NULL: no cache write is issued),
    B, a co-holder on the same sectors, backfills fine. A must not purge the range:
    B's sectors stay valid and the data is correct.
    """
    r = mkrig(mode=mode)
    L = 42
    base = L * LINE
    off, a_bytes, b_bytes = 8 * KiB, 16 * KiB, 20 * KiB   # the sizes tell the buffers apart
    fired = []

    def hook(pages):
        if pages == a_bytes // 4096 and not fired:
            fired.append(pages)
            return True
        return False

    r.hold_core_reads()
    r.hold_backfill()
    Data.alloc_fail_hook = hook
    a = r.read(base + off, a_bytes)
    (ha,) = r.wait_core_held(1)
    assert fired, "the allocation failure was not injected"
    Data.alloc_fail_hook = None
    b = r.read(base + off, b_bytes)
    held = r.wait_core_held(2)
    hb = next(h for h in held if h.nbytes == b_bytes)
    r.core_gate.stop_holding()
    if order == "co_holder_first":
        r.core_gate.release(hb)
        (wb,) = r.wait_cache_held(1)
        r.cache_gate.release(wb)
        b.wait()
        r.queue.settle()
        r.core_gate.release(ha)                          # A: no buffer, no cache write
        a.wait()
    else:
        r.core_gate.release(ha)
        a.wait()
        r.queue.settle()
        r.core_gate.release(hb)
        (wb,) = r.wait_cache_held(1)
        r.cache_gate.release(wb)
        b.wait()
    r.cache_gate.stop_holding()
    r.settle()
    r.expect(a); r.expect(b)
    assert r.cache_data_writes() == 1, "A issued a cache write without a buffer"
    lc = r.cline(L)
    assert lc >= 0
    valid = line_bits(r.cache, lc)[0]
    assert all(valid[16:56]), "co-holder's sectors were purged by the failed allocation"
    c = r.counters()
    assert c["gen_skipped"] == 0 and c["unmapped"] == 0, c
    n0 = r.core_reads()
    r.expect(r.read(base + off, b_bytes).wait())         # a hit
    assert r.core_reads() == n0
    r.check()


@pytest.mark.parametrize("x_released", ["after_failure", "before_failure"])
@pytest.mark.parametrize("layout", ["sequential", "coalesced"])
def test_failed_wide_backfill_over_hit_line(mkrig, mode, layout, x_released):
    """
    M's backfill is one cache write over three physically contiguous lines whose
    middle line L1 is fully valid (LOOKUP_HIT), so it rewrites L1 too. It fails and
    scribbles all of them. X, a co-holder starting at L1, finds L1 a hit and writes only
    L2's part; it succeeds. X must not mark L1 valid (it did not write it), and M's
    purge covers L1: later reads return correct data.
      sequential: L0 and L1 are valid in M's range, L2 is new: M takes the early
        sequential branch of _ocf_backfill_do (all lines hit or inserted);
      coalesced: L0 and L2 are partly valid (LOOKUP_HIT_INVALID): M takes the loop that
        merges contiguous lines into one write, the middle hit line included.
    """
    r = mkrig(mode=mode)
    L0, L1, L2 = 50, 51, 52
    b0 = L0 * LINE
    if layout == "sequential":
        r.expect(r.read(b0, 2 * LINE).wait())            # L0, L1 mapped, contiguous
    else:
        r.expect(r.read(b0 + 48 * KiB, 16 * KiB + LINE + 16 * KiB).wait())  # L0..L2, partly
    r.settle()
    assert r.cline(L1) == r.cline(L0) + 1
    start, nbytes = b0 + 32 * KiB, 2 * LINE              # L0 tail, all of L1, L2 head
    x_start, x_bytes = (start, nbytes) if layout == "sequential" else (b0 + LINE, 96 * KiB)
    r.core_gate.reset_log()
    r.cache_gate.reset_log()
    r.hold_core_reads()
    r.hold_backfill()
    m = r.read(start, nbytes)
    (hm,) = r.wait_core_held(1)
    assert r.cline(L2) == r.cline(L1) + 1, "L2 not contiguous"
    x = r.read(x_start, x_bytes)
    held = r.wait_core_held(2)
    hx = next(h for h in held if h is not hm)
    r.core_gate.stop_holding()
    r.core_gate.release(hm)
    (wm,) = r.wait_cache_held(1)
    assert wm.nbytes == nbytes, "M's backfill is not one wide write over L1: %r" % wm
    if x_released == "before_failure":
        r.core_gate.release(hx)
        wx, = [h for h in r.wait_cache_held(2) if h is not wm]
        assert wx.nbytes == 32 * KiB, "X must write only L2's part: %r" % wx
        r.cache_gate.release(wm, error=True)             # scribbles L0 tail, L1, L2 head
        m.wait()
        r.queue.settle()
        r.cache_gate.release(wx)
    else:
        r.cache_gate.release(wm, error=True)
        m.wait()
        lc1 = r.cline(L1)
        # M's purge runs on the queue: the valid L1 it rewrote is invalid again
        wait_for(lambda: not any(line_bits(r.cache, lc1)[0]), "M's purge")
        r.core_gate.release(hx)
        (wx,) = r.wait_cache_held(1)
        assert wx.nbytes == 32 * KiB, "X must write only L2's part: %r" % wx
        r.cache_gate.release(wx)
    x.wait()
    r.cache_gate.stop_holding()
    r.settle()
    r.expect(m); r.expect(x)
    c = r.counters()
    assert c["gen_skipped"] == (1 if x_released == "before_failure" else 0), c
    # the scribbled lines are not valid garbage: a read returns the core's data
    for a, n in ((b0, 2 * LINE), (start, nbytes), (L1 * LINE, LINE)):
        r.expect(r.read(a, n).wait())
    r.check(leak_lines_ok=True)


@pytest.mark.parametrize("release", ["during_stop", "before_stop"])
def test_cache_stop_with_shared_misses_mid_backfill(mkrig, mode, release):
    """
    Shared misses on one line have read the core and wait for their cache writes (held
    by the gate); a writer and a hit queue behind them. Stop the cache: it must not
    hang once the writes complete, and a reload sees consistent data and idle locks.
    """
    r = mkrig(mode=mode)
    L = 53
    base = L * LINE
    r.hold_core_reads()
    r.hold_backfill()
    ms = [r.read(base + 8 * KiB + k * 4 * KiB, 8 * KiB) for k in range(4)]
    held = r.wait_core_held(4)
    r.core_gate.stop_holding()
    r.core_gate.release_all()
    r.wait_cache_held(4)                                 # backfills in flight
    wdata = pattern(54, (base + 48 * KiB) // SEC, 4 * KiB // SEC)
    w = r.write(base + 48 * KiB, wdata)
    q = r.read(base + 8 * KiB, 4 * KiB)
    r.wait_lock_waiting(2)
    err = []

    def stop():
        try:
            r.cache.stop()
        except Exception as e:  # noqa
            err.append(e)

    r.stopped = True
    if release == "before_stop":
        r.cache_gate.stop_holding()
        r.cache_gate.release_all()
    t = threading.Thread(target=stop)
    t.start()
    if release == "during_stop":
        time.sleep(0.3)
        assert t.is_alive(), "stop finished with backfills still held"
        r.cache_gate.stop_holding()
    end = time.time() + 30
    while t.is_alive() and time.time() < end:
        r.cache_gate.release_all()
        r.core_gate.release_all()
        t.join(0.01)
    assert not t.is_alive(), "cache stop hung with shared misses mid-backfill"
    assert not err, err
    for rq in ms + [w, q]:
        rq.wait(10)
    r.vol.close()
    # reload: the metadata is consistent, locks are idle, data is right
    cache2 = Cache.load_from_device(r.cache_gate, open_cores=False)
    try:
        core2 = Core.using_device(r.core_gate)
        cache2.add_core(core2, try_add=True)
        core2.set_seq_cut_off_policy(SeqCutOffPolicy.NEVER)
        vol2 = CoreVolume(core2)
        vol2.open()
        q2 = cache2.get_default_queue()
        for a in range(0, r.core_size, 256 * KiB):
            d = Data(256 * KiB)
            vol2.sync_io(q2, a, d, R)
            r.check_data_range(a, d.get_bytes())
        sc = scan_lines(cache2, core2)
        assert sc["busy"] == 0 and sc["waiters"] == 0, sc
        vol2.close()
    finally:
        cache2.stop()


def _flush_in_thread(r, box):
    def run():
        try:
            r.cache.flush()
        except Exception as e:  # noqa
            box.append(e)

    t = threading.Thread(target=run)
    t.start()
    return t


def test_wb_dirty_neighbour_goes_exclusive(mkrig):
    """Misses whose range has a dirty line take it exclusively, one at a time; clean ones share"""
    r = mkrig(mode=CacheMode.WB)
    L0, L1 = 60, 61
    b0 = L0 * LINE
    r.expect(r.read(b0, 8 * KiB).wait())                    # L0 clean
    r.swrite(b0 + LINE, pattern(61, (b0 + LINE) // SEC, 4 * KiB // SEC))   # L1 dirty
    r.settle()
    # misses on the clean line alone share it
    r.hold_core_reads()
    c0 = r.counters()
    clean = [r.read(b0 + 16 * KiB + k * 8 * KiB, 8 * KiB) for k in range(2)]
    r.wait_core_held(2)
    assert r.counters()["locked"] == c0["locked"] + 2
    r.drain()
    # misses spanning the dirty neighbour are exclusive: one core read at a time
    r.core_gate.reset_log()
    r.core_gate.hold_when(lambda rw, a, n: True)            # also the cleaning write: the line stays dirty
    c1 = r.counters()
    span = [r.read(b0 + 40 * KiB + k * 8 * KiB, LINE) for k in range(2)]
    r.core_gate.wait_held(1)
    r.wait_lock_waiting(1)
    time.sleep(0.2)
    assert len(r.core_gate.held) == 1, "misses over a dirty line ran in parallel"
    assert r.counters()["locked"] == c1["locked"], "dirty range took the shared lock"
    r.drain()
    assert r.core_gate.max_held == 1, r.core_gate.max_held
    for q in clean + span:
        r.expect(q)
    r.check()                                               # flushes: core has the dirty data


def test_wb_dirty_restart_while_flush_runs(mkrig):
    """
    M queues shared behind a writer W; W dirties the line and a flush starts, then M
    is granted, finds the line dirty and restarts. Flush and M race for the line.
    """
    r = mkrig(mode=CacheMode.WB)
    L = 62
    base = L * LINE
    r.expect(r.read(base, 8 * KiB).wait())
    r.settle()
    r.hold_backfill()
    wdata = pattern(62, (base + 32 * KiB) // SEC, 4 * KiB // SEC)
    w = r.write(base + 32 * KiB, wdata)
    (ww,) = r.wait_cache_held(1)
    m = r.read(base + 16 * KiB, 8 * KiB)
    r.wait_lock_waiting(1)
    r.hold_core_reads()
    r.cache_gate.stop_holding()
    box = []
    r.cache_gate.release(ww)                                # W completes, the line is dirty
    w.wait()
    t = _flush_in_thread(r, box)
    # M restarts (dirty) and flush wants the line too: both must get through
    end = time.time() + 20
    while not m.done and time.time() < end:
        for h in r.core_held():
            r.core_gate.release(h)
        time.sleep(0.002)
    r.core_gate.stop_holding()
    r.core_gate.release_all()
    m.wait()
    t.join(30)
    assert not t.is_alive(), "flush hung"
    assert not box, box
    r.settle()
    assert r.counters()["restarted"] >= 1, r.counters()
    r.expect(m)
    assert r.read(base + 32 * KiB, 4 * KiB).wait().data() == wdata
    r.check()


@pytest.mark.parametrize("seed", [3, 4])
def test_wb_flush_races_shared_misses(mkrig, seed):
    """Rounds of dirtying some lines, then misses over the same lines while a flush runs"""
    rnd = random.Random(seed)
    r = mkrig(mode=CacheMode.WB, core_size=Size.from_MiB(16), cache_size=CACHE_FULL, seed=seed)
    NL = 4
    SPAN = NL * LINE
    deadline = time.time() + 70
    for rnd_no in range(25):
        assert time.time() < deadline, "out of time"
        win = rnd.randrange(0, 200) * LINE
        written = []
        for _ in range(rnd.randrange(1, 4)):                # dirty sectors in random lines
            a = win + rnd.randrange(0, SPAN // (4 * KiB)) * 4 * KiB
            n = min(rnd.randrange(1, 5) * 4 * KiB, win + SPAN - a)
            if any(a < b + m and b < a + n for b, m in written):
                continue
            written.append((a, n))
            r.swrite(a, pattern(rnd.randrange(1, 1 << 20), a // SEC, n // SEC))
        r.hold_core_reads()
        reads = []
        for _ in range(rnd.randrange(4, 8)):
            a = win + rnd.randrange(0, SPAN // (4 * KiB)) * 4 * KiB
            n = min(rnd.choice([8 * KiB, 40 * KiB, 80 * KiB]), win + SPAN - a)
            if not any(a < b + m and b < a + n for b, m in written):
                reads.append(r.read(a, n))
        box = []
        t = _flush_in_thread(r, box)
        end = time.time() + 30
        while not all(q.done for q in reads):
            assert time.time() < end, "round %d hung" % rnd_no
            held = r.core_held()
            if held:
                r.core_gate.release(rnd.choice(held))
            else:
                time.sleep(0.001)
        r.core_gate.stop_holding()
        r.core_gate.release_all()
        t.join(30)
        assert not t.is_alive(), "flush hung in round %d" % rnd_no
        assert not box, box
        r.settle()
        for q in reads:
            r.expect(q)
    r.check()
    c = r.counters()
    print("wb flush stress counters", c)
    assert c["locked"] > 20, c


def _wave_reads(r, base, off, step, count, span=4 * KiB):
    return [r.read(base + off + (k % step) * span, span) for k in range(count)]


def test_cap_misses_interleaved_with_writers(mkrig, mode):
    """More shared misses than the class holds on one hot line, with writers between"""
    r = mkrig(mode=mode)
    L = 43
    base = L * LINE
    N = 140
    r.hold_core_reads()
    wave1 = _wave_reads(r, base, 0, 8, N)
    r.wait_core_held(MISS_CAP_N, timeout=60)
    r.wait_lock_waiting(N - MISS_CAP_N, timeout=60)
    assert r.lines_state(L)[1] == 0xFE
    w1 = r.write(base + 48 * KiB, pattern(1, (base + 48 * KiB) // SEC, 4 * KiB // SEC))
    wave2 = _wave_reads(r, base, 32 * KiB, 4, N)          # queue behind w1
    r.wait_lock_waiting(N - MISS_CAP_N + 1 + N, timeout=60)
    assert len(r.core_held()) == MISS_CAP_N, "a miss joined past the queued writer"
    w2 = r.write(base + 56 * KiB, pattern(2, (base + 56 * KiB) // SEC, 4 * KiB // SEC))
    wave3 = _wave_reads(r, base, 16 * KiB, 4, N)
    r.drain(timeout=80)
    assert w1.err == 0 and w2.err == 0
    for q in wave1 + wave2 + wave3:
        r.expect(q)
    r.check()


def test_cap_hits_interleaved_with_writers(mkrig, mode):
    """More hits than the reader count holds on one hot line, with writers between"""
    r = mkrig(mode=mode)
    L = 44
    base = L * LINE
    r.expect(r.read(base, 32 * KiB).wait())
    r.settle()
    N = 140
    hold_cache_reads(r)
    wave1 = _wave_reads(r, base, 0, 8, N)
    wait_cache_reads_held(r, HIT_CAP_N)
    r.wait_lock_waiting(N - HIT_CAP_N, timeout=60)
    assert r.lines_state(L)[1] == 0x7F
    w1 = r.write(base + 48 * KiB, pattern(3, (base + 48 * KiB) // SEC, 4 * KiB // SEC))
    wave2 = _wave_reads(r, base, 0, 8, N)
    r.wait_lock_waiting(N - HIT_CAP_N + 1 + N, timeout=60)
    assert len(r.cache_gate.held_ios(lambda rw, a, n: rw == R)) == HIT_CAP_N
    r.drain(timeout=80)
    assert w1.err == 0
    for q in wave1 + wave2:
        r.expect(q)
    r.check()


def test_cap_mixed_classes_waves(mkrig, mode):
    """Waves of shared misses, hits, a writer and shared misses again, each over a class cap"""
    r = mkrig(mode=mode)
    L = 45
    base = L * LINE
    r.expect(r.read(base + 16 * KiB, 8 * KiB).wait())       # sectors 16..24 KiB valid
    r.settle()
    N = 130
    r.hold_core_reads()
    hold_cache_reads(r)
    m1 = _wave_reads(r, base, 32 * KiB, 4, N)
    r.wait_core_held(MISS_CAP_N, timeout=60)
    hits = [r.read(base + 16 * KiB + (k % 2) * 4 * KiB, 4 * KiB) for k in range(N)]
    w = r.write(base + 56 * KiB, pattern(5, (base + 56 * KiB) // SEC, 4 * KiB // SEC))
    m2 = _wave_reads(r, base, 40 * KiB, 4, N)
    r.wait_lock_waiting(N - MISS_CAP_N + N + 1 + N, timeout=60)
    assert len(r.core_held()) == MISS_CAP_N
    r.drain(timeout=80)
    assert w.err == 0
    for q in m1 + hits + m2:
        r.expect(q)
    r.check()


@pytest.mark.parametrize("seed", [11, 12])
def test_multi_line_overlap_stress(mkrig, mode, seed):
    """
    Overlapping multi-line shared misses and multi-line writers in random order and
    sizes over a few lines, released in random order, under a wall-clock limit. Writers
    cover sectors no other request touches, but share lines with the misses.
    """
    rnd = random.Random(seed * 100 + (1 if mode == CacheMode.WB else 0))
    r = mkrig(mode=mode, core_size=Size.from_MiB(16), cache_size=CACHE_FULL, seed=seed)
    NL = 5
    SPAN = NL * LINE
    deadline = time.time() + 70
    total = 0
    for batch in range(60):
        assert time.time() < deadline, "stress ran out of wall-clock time (hang?)"
        win = rnd.randrange(0, 256 - NL) * LINE
        r.core_gate.hold_when(lambda rw, a, n: rw == R and rnd.random() < 0.85)
        if rnd.random() < 0.5:
            r.hold_backfill()
        taken = []

        def free(a, n):
            return not any(a < b + m and b < a + n for b, m in taken)

        batch_reqs = []
        for _ in range(rnd.randrange(1, 4)):
            a = win + rnd.randrange(0, SPAN // (4 * KiB)) * 4 * KiB
            n = min(rnd.choice([4 * KiB, 8 * KiB, LINE + 4 * KiB, 2 * LINE + 8 * KiB, 3 * LINE]),
                    win + SPAN - a)
            if free(a, n):
                taken.append((a, n))
                batch_reqs.append(r.write(a, pattern(rnd.randrange(1, 1 << 20), a // SEC, n // SEC)))
        for _ in range(rnd.randrange(6, 12)):
            a = win + rnd.randrange(0, SPAN // (4 * KiB)) * 4 * KiB
            n = min(rnd.choice([8 * KiB, 40 * KiB, LINE + 8 * KiB, 2 * LINE + 8 * KiB, 3 * LINE]),
                    win + SPAN - a)
            if free(a, n):
                batch_reqs.append(r.read(a, n))
        total += len(batch_reqs)
        end = time.time() + 30
        while not all(q.done for q in batch_reqs):
            assert time.time() < end, "stress batch %d hung" % batch
            held = [(r.core_gate, h) for h in r.core_held()] + \
                   [(r.cache_gate, h) for h in r.held_cache()]
            if not held:
                time.sleep(0.001)
                continue
            g, h = rnd.choice(held)
            g.release(h)
        r.core_gate.stop_holding()
        r.cache_gate.stop_holding()
        r.core_gate.release_all()
        r.cache_gate.release_all()
        r.settle()
        for q in batch_reqs:
            assert q.err == 0
            if q.rw == R:
                r.expect(q)
        if batch % 20 == 19:
            r.check(flush=False)
    r.check()
    c = r.counters()
    print("multi-line stress counters", total, c)
    assert c["locked"] > 50, c


# ------------------------------------------------- occupancy skew: evicting a leftover line
#
# A line left mapped with no valid sector (a hit waited on it when a miss failed)
# was already counted out of cached_clines by __set_cache_line_invalid /
# set_cache_line_invalid_keep_mapped. ocf_lru_invalidate() decrements it again when
# eviction later takes the line. The cases above refill the leftover by reading it
# back, so they never saw this.

def make_leftover_line(r, line):
    """Leave `line` mapped with no valid sector, as test_hit_vs_failing_partial_hit_backfill"""
    base = line * LINE
    s_off, s_len = 16 * KiB, 8 * KiB
    r.expect(r.read(base + s_off, s_len).wait())     # S valid and clean
    r.settle()
    r.hold_core_reads()
    r.hold_backfill()
    m = r.read(base + 8 * KiB, 32 * KiB)             # covers S plus invalid sectors
    (hm,) = r.wait_core_held(1)
    r.core_gate.stop_holding()
    r.core_gate.release(hm)
    (wm,) = r.wait_cache_held(1)
    box = {}

    def issue_h():
        box["h"] = r.read(base + s_off, s_len)
        r.wait_lock_waiting(1)                       # queued behind M
        box["in_window"] = box["h"].ev.wait(WINDOW)

    r.cache_gate.release(wm, error=True, between=issue_h)
    m.wait()
    box["h"].wait()
    r.cache_gate.stop_holding()
    r.settle()
    return box["h"]


def occupancy_blocks(r):
    return r.core.get_stats()["usage"]["occupancy"]["value"]


def test_evicted_leftover_line_occupancy(mkrig, mode, knob):
    r = mkrig(mode=mode, knob=knob, cache_size=CACHE_FULL, core_size=Size.from_MiB(16))
    nl = r.cache.get_stats()["conf"]["size"].B // LINE
    LEFT = 20
    make_leftover_line(r, LEFT)
    sc = scan_lines(r.cache, r.core)
    occ = occupancy_blocks(r)
    print("after leftover: %r occupancy %d blocks" % (sc, occ))
    pre_skew = occ - sc["mapped_valid"] * (LINE // 4096)
    has_leftover = r.cline(LEFT) >= 0 and sc["mapped_invalid"] == 1
    # evict: read twice the cache size of other core lines
    for l in range(100, 100 + 2 * nl):
        r.expect(r.read(l * LINE, LINE).wait())
    r.settle()
    sc = scan_lines(r.cache, r.core)
    occ = occupancy_blocks(r)
    print("leftover present before eviction: %s; after: leftover mapped %s %r occupancy %d blocks (expected %d)" % (
        has_leftover, r.cline(LEFT) >= 0, sc, occ, sc["mapped_valid"] * (LINE // 4096)))
    assert r.cline(LEFT) < 0, "leftover line was not evicted"
    print("skew before eviction: %d blocks" % pre_skew)
    assert occ == sc["mapped_valid"] * (LINE // 4096), \
        "occupancy %d blocks != %d mapped lines after evicting the leftover line" % (occ, sc["mapped_valid"])
    r.check()


@pytest.mark.parametrize("fail", ["core_read", "backfill"])
def test_evicted_never_valid_line_occupancy(mkrig, mode, knob, fail):
    """
    A line mapped by a miss that never got a valid sector, left mapped because a
    request waited on it when the miss failed, then evicted unread. The waiter is a
    sequential-cutoff read: it takes the line's plain-reader lock (queued behind the
    miss) and goes to the core, so it neither refills nor unmaps the line.
    """
    r = mkrig(mode=mode, knob=knob, cache_size=CACHE_FULL, core_size=Size.from_MiB(16))
    nl = r.cache.get_stats()["conf"]["size"].B // LINE
    NEW = 20
    base = NEW * LINE
    # sequential read stream ending at `base`, so a read at `base` is cut off to pass-through
    r.core.set_seq_cut_off_policy(SeqCutOffPolicy.ALWAYS)
    r.core.set_seq_cut_off_threshold(Size.from_KiB(64))
    r.core.set_seq_cut_off_promotion(1)
    r.expect(r.read(base - 64 * KiB, 32 * KiB).wait())
    r.expect(r.read(base - 32 * KiB, 32 * KiB).wait())
    r.settle()
    assert r.cline(NEW) < 0
    r.hold_core_reads()
    if fail == "backfill":
        r.hold_backfill()
    m = r.read(base + 32 * KiB, 8 * KiB)             # miss on a fresh line
    (hm,) = r.wait_core_held(1)
    if fail == "core_read":
        r.core_gate.stop_holding()
    else:
        r.core_gate.stop_holding()
        r.core_gate.release(hm)
        (wm,) = r.wait_cache_held(1)
    assert r.cline(NEW) >= 0
    pt = r.read(base, 8 * KiB)                       # cut off, queued behind M on the line
    r.wait_lock_waiting(1)
    assert not pt.done
    if fail == "core_read":
        r.core_gate.release(hm, error=True)
    else:
        r.cache_gate.release(wm, error=True)
    m.wait()
    pt.wait()
    assert (m.err != 0) == (fail == "core_read")     # a failed backfill does not fail the read
    r.expect(pt)
    r.cache_gate.stop_holding()
    r.settle()
    sc = scan_lines(r.cache, r.core)
    left = r.cline(NEW) >= 0 and sc["mapped_invalid"] == 1
    # the warm-up reads left valid lines; the occupancy counts only those
    print("never-valid line left mapped before eviction: %s %r occupancy %d blocks" % (
        left, sc, occupancy_blocks(r)))
    assert left, "scenario did not leave the never-valid line mapped: %r" % sc
    assert occupancy_blocks(r) == sc["mapped_valid"] * (LINE // 4096)
    r.core.set_seq_cut_off_policy(SeqCutOffPolicy.NEVER)
    for l in range(100, 100 + 2 * nl):
        r.expect(r.read(l * LINE, LINE).wait())
    r.settle()
    sc = scan_lines(r.cache, r.core)
    occ = occupancy_blocks(r)
    print("after eviction: leftover mapped %s %r occupancy %d blocks (expected %d)" % (
        r.cline(NEW) >= 0, sc, occ, sc["mapped_valid"] * (LINE // 4096)))
    assert r.cline(NEW) < 0, "never-valid line was not evicted"
    assert occ == sc["mapped_valid"] * (LINE // 4096), \
        "occupancy %d blocks != %d mapped lines after evicting the never-valid line" % (occ, sc["mapped_valid"])
    r.check()
