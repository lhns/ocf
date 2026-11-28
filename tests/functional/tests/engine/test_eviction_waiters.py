#
# Copyright(c) 2026 Unvertical
# SPDX-License-Identifier: BSD-3-Clause
#
"""
Eviction must not remap a cache line that a request is queued on.

Eviction takes the victim's line lock, then its hash bucket lock, then checks
for lock waiters; a request queues on a line only while holding the line's
hash bucket, so once eviction holds the bucket the check is final. The
sequential-neighbour path (lru_req_next_cline, "cline + 1") did not check.
A request queued in the window between the victim's line lock and its hash
bucket lock then resumed with its line mapping another core line: the shared
refresh fails it with "Inconsistent request" (EINVAL); discard, which does
not refresh, purges the line it no longer owns.

Only submit paths that queue on a line without touching its LRU list while
holding the bucket are exposed: the generic paths (ocf_engine_prepare_clines)
mark the line hot after queueing, which waits for the LRU list lock eviction
holds for the whole window. Exposed: fast read and write (traverse marks hot
before queueing), PT and WO reads, WI and discard.

The window cannot be hit on purpose, so the test fakes it: a hook holds the
victim's line lock, the request queues, the hook drops the hold without
waking the waiter, and a real eviction then runs through cline + 1.
"""

import threading
import time
from ctypes import CDLL, c_bool, c_int, c_int64, c_uint16, c_uint32, c_uint64, c_void_p

import pytest

from pyocf.ocf import OcfLib
from pyocf.types.cache import Cache, CacheMode, CacheLineSize, CleaningPolicy
from pyocf.types.core import Core
from pyocf.types.data import Data
from pyocf.types.io import IoDir, Sync
from pyocf.types.volume import RamVolume
from pyocf.types.volume_core import CoreVolume
from pyocf.utils import Size

lib = OcfLib.getInstance()
lib.ocf_core_get_id.restype = c_uint16
lib.ocf_core_get_id.argtypes = [c_void_p]
for name, res, args in [
    ("ocf_test_cline_hold", c_int, [c_void_p, c_uint32]),
    ("ocf_test_cline_drop_hold", c_int, [c_void_p, c_uint32]),
    ("ocf_test_cline_wake_waiters", None, [c_void_p, c_uint32]),
    ("ocf_test_cline_waiters", c_bool, [c_void_p, c_uint32]),
    ("ocf_test_cline_hot", c_bool, [c_void_p, c_uint32]),
    ("ocf_test_lookup_cline", c_int64, [c_void_p, c_uint16, c_uint64]),
    ("ocf_test_lru_list_of", c_uint32, [c_uint32]),
    ("ocf_test_part_max_size", c_uint32, [c_void_p, c_uint16]),
]:
    getattr(lib, name).restype = res
    getattr(lib, name).argtypes = args
libc = CDLL(None)

LINE = Size.from_KiB(64).B
CLS_P = 1  # small partition, evicts itself
CLS_PT, CLS_WI = 2, 3
E_LINES = (100, 101)  # core lines of the evicting write


def log_out(capfd):
    """OCF log so far; ENV_WARN is a bare printf, flush libc's buffer first"""
    libc.fflush(None)
    return capfd.readouterr().out


def content(seq, core_line, nlines=1):
    return b"".join(
        bytes([seq % 251, (core_line + i) % 251]) * (LINE // 2) for i in range(nlines)
    )


class Rig:
    def __init__(self, ctx):
        self.cache = Cache.start_on_device(
            RamVolume(Size.from_MiB(100)),
            cache_mode=CacheMode.WB,
            cache_line_size=CacheLineSize.LINE_64KiB,
        )
        self.cache.set_cleaning_policy(CleaningPolicy.NOP)
        self.core = Core.using_device(RamVolume(Size.from_MiB(16)))
        self.cache.add_core(self.core)
        self.vol = CoreVolume(self.core)
        self.vol.open()
        self.queue = self.cache.get_default_queue()
        self.h = self.cache.cache_handle
        self.core_id = lib.ocf_core_get_id(self.core.handle)
        self.cache.configure_partition(part_id=CLS_P, name="p", max_size=1, priority=1,
                                       cache_mode=CacheMode.WB)
        self.cache.configure_partition(part_id=CLS_PT, name="pt", max_size=100, priority=1,
                                       cache_mode=CacheMode.PT)
        self.cache.configure_partition(part_id=CLS_WI, name="wi", max_size=100, priority=1,
                                       cache_mode=CacheMode.WI)

    def io(self, core_line, nlines, rw, io_class, data=None):
        io = self.vol.new_io(self.queue, core_line * LINE, nlines * LINE, rw, io_class, 0)
        buf = Data.from_bytes(data) if data is not None else Data(nlines * LINE)
        io.set_data(buf)
        return io, buf

    def write(self, core_line, seq, nlines=1, io_class=CLS_P):
        data = content(seq, core_line, nlines)
        io, _ = self.io(core_line, nlines, IoDir.WRITE, io_class, data)
        assert Sync(io).submit().results["err"] == 0
        return data

    def read(self, core_line, io_class=0):
        io, buf = self.io(core_line, 1, IoDir.READ, io_class)
        assert Sync(io).submit().results["err"] == 0
        return buf.get_bytes()

    def cline(self, core_line):
        return lib.ocf_test_lookup_cline(self.h, self.core_id, core_line)

    def finish(self):
        self.vol.close()
        self.cache.stop()


def setup_victim(r):
    """
    Fill partition P with clean lines of one LRU list from one read miss:
    core line 0 gets line V-1, the list tail (the test checks that eviction
    takes it), core line 1 gets V. Returns the core lines of V-1 and V.
    """
    n = lib.ocf_test_part_max_size(r.h, CLS_P)
    assert 4 <= n <= 32, n
    for cl in range(n):
        r.write(cl, seq=1, io_class=CLS_PT)  # core only
    # one read miss of all n: clean lines from one LRU list, in order
    io, _ = r.io(0, n, IoDir.READ, CLS_P)
    assert Sync(io).submit().results["err"] == 0
    r.cache.settle()  # cache insert done, line locks released
    lines = [r.cline(cl) for cl in range(n)]
    assert lines[1] == lines[0] + 1, "lines not allocated in order: %r" % lines
    assert len({lib.ocf_test_lru_list_of(v) for v in lines}) == 1, lines
    return 0, 1


def cool(r, v, a, x, n):
    """
    Make V cold by hitting other cold lines of P (not V-1), as concurrent
    hits could between B marking V hot and queueing on it
    """
    others = [cl for cl in range(n) if cl not in (a, x)]
    for _ in range(4 * n):
        if not lib.ocf_test_cline_hot(r.h, v):
            return
        cl = next(cl for cl in others if not lib.ocf_test_cline_hot(r.h, r.cline(cl)))
        r.read(cl, io_class=CLS_P)
    assert not lib.ocf_test_cline_hot(r.h, v), "could not make V cold"


class Waiter:
    """Request B on core line x, run in a thread"""

    def __init__(self, r, kind, x):
        self.r, self.kind, self.x = r, kind, x
        self.res = {}
        self.data = None
        self.t = threading.Thread(target=self.run)

    def run(self):
        r, x = self.r, self.x
        if self.kind in ("rd", "pt"):
            io, buf = r.io(x, 1, IoDir.READ, CLS_PT if self.kind == "pt" else CLS_P)
            self.res["err"] = Sync(io).submit().results["err"]
            self.res["data"] = buf.get_bytes()
        elif self.kind in ("wb", "wi"):
            self.data = content(3, x)
            io, _ = r.io(x, 1, IoDir.WRITE, CLS_WI if self.kind == "wi" else CLS_P, self.data)
            self.res["err"] = Sync(io).submit().results["err"]
        elif self.kind == "discard":
            io = r.vol.new_io(r.queue, x * LINE, LINE, IoDir.WRITE, 0, 0)
            io.set_data(Data(byte_count=0), 0)
            self.res["err"] = Sync(io).submit_discard().results["err"]


@pytest.mark.parametrize("kind", ["rd", "wb", "pt", "wi", "discard"])
def test_cline_neighbour_eviction_skips_waited_line(pyocf_ctx, capfd, kind):
    """
    B (kind) queues on line V (core line x) while V's lock is held; the hold
    is dropped without waking B. A WB write E of two new core lines then
    evicts V-1 (LRU tail) and tries V as its cline + 1 neighbour. V must
    stay mapped to x, B must complete without error and E's data must
    survive.
    """
    r = Rig(pyocf_ctx)
    a, x = setup_victim(r)
    v = r.cline(x)
    x_data = content(1, x)
    assert v - 1 == r.cline(a)

    assert lib.ocf_test_cline_hold(r.h, v) == 0, "alock layout mirror does not match"
    b = Waiter(r, kind, x)
    held = True
    try:
        b.t.start()
        deadline = time.time() + 10
        while not lib.ocf_test_cline_waiters(r.h, v):
            assert time.time() < deadline and b.t.is_alive(), "B did not queue on V"
            time.sleep(0.001)
        # rd, wb and pt mark V hot before queueing (traverse)
        cool(r, v, a, x, lib.ocf_test_part_max_size(r.h, CLS_P))
        assert not lib.ocf_test_cline_hot(r.h, v)
        assert lib.ocf_test_cline_drop_hold(r.h, v) == 0
        held = False

        e_data = r.write(E_LINES[0], seq=4, nlines=2)
        assert r.cline(a) == -1, "eviction did not take V-1"
    finally:
        if held:
            lib.ocf_test_cline_drop_hold(r.h, v)
        lib.ocf_test_cline_wake_waiters(r.h, v)  # in case nothing granted V to B
        b.t.join(10)
    assert not b.t.is_alive()

    log = log_out(capfd)
    assert "Inconsistent request" not in log
    assert b.res["err"] == 0, "B failed: %d" % b.res["err"]
    if kind in ("rd", "pt"):
        assert b.res["data"] == x_data
    if kind in ("rd", "pt", "wb"):
        assert r.cline(x) == v, "V no longer maps x"
    if kind in ("wb", "wi"):
        assert r.read(x) == b.data
    elif kind == "discard":
        assert r.cline(x) == -1
    else:
        assert r.read(x) == x_data
    # E's data must survive (discard purging a line it no longer owns loses it)
    assert r.read(E_LINES[0]) == e_data[:LINE]
    assert r.read(E_LINES[1]) == e_data[LINE:]
    r.finish()
