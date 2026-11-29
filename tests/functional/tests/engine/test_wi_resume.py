#
# SPDX-License-Identifier: BSD-3-Clause
#
"""
A write-invalidate request that waited for a cache line lock must act on the
line state at the time it got the lock, not on the state seen when it looked
the line up. A write-back write granted the lock before it may have made the
range dirty; WI has to clean that data to the core before it overwrites the
core and drops the cache copy.

Crash model as in test_wt_over_dirty.py.
"""

import threading

import pytest

from pyocf.helpers import cline_lock_waiting
from pyocf.types.cache import CacheMode, CacheLineSize
from pyocf.types.io import IoDir, Sync
from pyocf.types.data import Data

from tests.utils.crash_rig import (
    Rig,
    BLK,
    ZERO,
    check_after_crash,
    log_out,
    pattern,
    wait_until,
)

LINE_BLOCKS = 16  # 64k cache line
CLS_WB, CLS_WT, CLS_WI = 1, 2, 3


def submit_async(r, blk, nblk, io_class, seq):
    """Write in a thread; returns (thread, content, result)"""
    vals = [pattern(seq, b) for b in range(blk, blk + nblk)]
    res = {}

    def run():
        io = r.vols[0].new_io(r.queue, blk * BLK, nblk * BLK, IoDir.WRITE, io_class, 0)
        io.set_data(Data.from_bytes(b"".join(vals)))
        res["err"] = Sync(io).submit().results["err"]

    t = threading.Thread(target=run)
    t.start()
    return t, vals, res


def wait_queued(r, n):
    """Wait until n requests wait for cache line locks"""
    wait_until(lambda: cline_lock_waiting(r.cache) == n, "%d requests queued on line locks" % n)


@pytest.mark.parametrize("dirty_outside", [False, True])
def test_wi_after_wb_write_in_lock_queue(pyocf_ctx, dirty_outside):
    """
    Line L (64k) is clean when WI looks it up (with dirty_outside, block 15 is
    dirty: the request info counts a line dirty if any of its blocks is, so WI
    cleans the line even without the fix; control case).
    Queue on L's lock: holder H (WT write, block 5, core write held), then a WB
    write W of blocks 0-3 (D1), then a WI write of blocks 0-1 (D2). WI looked
    the line up while it was clean. Once W is acknowledged the user flushes;
    WI's core write is held until then. After the power cut the range must read
    D1 or D2, never the content from before D1 (D0); blocks 2-3 (dirty, outside
    WI's range) read D1; block 15 keeps its content.
    """
    r = Rig(pyocf_ctx, CacheMode.WB, line_size=CacheLineSize.LINE_64KiB)
    r.set_class(CLS_WB, CacheMode.WB)
    r.set_class(CLS_WT, CacheMode.WT)
    r.set_class(CLS_WI, CacheMode.WI)
    d0 = r.write(0, nblk=2, io_class=CLS_WT)  # line mapped, clean
    r.bflush()  # D0 durable
    y1 = ZERO
    if dirty_outside:
        y1 = r.write(15, io_class=CLS_WB)
        r.bflush()
        assert r.dirty_lines() > 0

    def core_hold(kind, addr, n):
        return addr // BLK == 5 or hold_range[0]

    hold_range = [False]
    r.drives[0].hold_write = core_hold
    th, _, _ = submit_async(r, 5, 1, CLS_WT, 100)
    wait_until(lambda: r.drives[0].held, "H core write not held")

    tw, d1, rw = submit_async(r, 0, 4, CLS_WB, 101)
    wait_queued(r, 1)  # W is queued on the line lock
    twi, d2, rwi = submit_async(r, 0, 2, CLS_WI, 102)
    wait_queued(r, 2)  # WI looked the line up and is queued behind W
    assert tw.is_alive() and twi.is_alive()

    hold_range[0] = True  # WI's core write (or the clean before it) is held
    r.drives[0].release_writes(1)  # H completes, W gets the lock
    tw.join(10)
    assert not tw.is_alive() and rw["err"] == 0
    th.join(10)
    r.bflush()  # D1 is flushed by the user
    hold_range[0] = False
    r.drives[0].hold_write = None
    r.drives[0].release_writes()
    twi.join(10)
    assert not twi.is_alive() and rwi["err"] == 0

    r.crash()
    # blocks 2-3 are outside WI's range: dirty D1 must survive
    for i in (2, 3):
        check_after_crash(r, i, d1[i], None)
    for i in range(2):
        check_after_crash(r, i, d1[i], d2[i], older=d0[i])
    check_after_crash(r, 15, y1, None)
    r.finish()


# --- Guards of the shared refresh path (not reproducers): WI waiting behind
# requests that empty or skip the line ---

CLS_PT, CLS_OFF = 4, 5
HELD_BLK = 5


def hold_line0(r):
    """WT write of block 5 with its core write held: holds line 0's lock"""
    r.drives[0].hold_write = lambda kind, addr, n: addr // BLK == HELD_BLK
    th, _, _ = submit_async(r, HELD_BLK, 1, CLS_WT, 100)
    wait_until(lambda: r.drives[0].held, "H core write not held")
    return th


def release(r, *threads):
    r.drives[0].hold_write = None
    r.drives[0].release_writes()
    for t in threads:
        t.join(10)
        assert not t.is_alive()


def core_blocks(r, blk, n):
    return [bytes(r.drives[0].view(b * BLK, BLK)) for b in range(blk, blk + n)]


def occupancy(r):
    return r.cores[0].get_stats()["usage"]["occupancy"]["value"]


def wi_rig(ctx):
    r = Rig(ctx, CacheMode.WT, line_size=CacheLineSize.LINE_64KiB)
    r.set_class(CLS_WT, CacheMode.WT)
    r.set_class(CLS_WI, CacheMode.WI)
    r.set_class(CLS_PT, CacheMode.PT)
    return r


@pytest.mark.parametrize("second", [CLS_WI, CLS_PT])
def test_wi_waiter_on_line_emptied_by_wi(pyocf_ctx, capfd, second):
    """
    Line 0 has blocks 0-1 and 5 valid. WI1 (blocks 0-5) purges all valid
    sectors while WI2 (blocks 8-9, WI or PT write) waits for the line: the
    line must stay mapped for WI2 (it has waiters) and WI2 must not fail.
    """
    r = wi_rig(pyocf_ctx)
    r.write(0, nblk=2, io_class=CLS_WT)
    th = hold_line0(r)
    t1, d1, r1 = submit_async(r, 0, 6, CLS_WI, 101)
    wait_queued(r, 1)
    t2, d2, r2 = submit_async(r, 8, 2, second, 102)
    wait_queued(r, 2)
    assert t1.is_alive() and t2.is_alive()
    release(r, th, t1, t2)

    assert "Inconsistent request" not in log_out(capfd)
    assert r1["err"] == 0 and r2["err"] == 0
    assert core_blocks(r, 0, 6) == d1
    assert core_blocks(r, 8, 2) == d2
    assert occupancy(r) == 0
    r.finish()


def test_wi_waits_behind_discard(pyocf_ctx, capfd):
    """A WI write queued behind a discard that purges the whole line"""
    r = wi_rig(pyocf_ctx)
    r.write(0, nblk=LINE_BLOCKS, io_class=CLS_WT)
    th = hold_line0(r)
    res = {}

    def discard():
        io = r.vols[0].new_io(r.queue, 0, LINE_BLOCKS * BLK, IoDir.WRITE, 0, 0)
        res["err"] = Sync(io).submit_discard().results["err"]

    td = threading.Thread(target=discard)
    td.start()
    wait_queued(r, 1)
    twi, d2, rwi = submit_async(r, 2, 2, CLS_WI, 102)
    wait_queued(r, 2)
    assert td.is_alive() and twi.is_alive()
    release(r, th, td, twi)

    assert "Inconsistent request" not in log_out(capfd)
    assert res["err"] == 0 and rwi["err"] == 0
    assert core_blocks(r, 2, 2) == d2
    assert occupancy(r) == 0
    r.finish()


def test_wb_fallback_to_wi_waits(pyocf_ctx, capfd):
    """
    A WB write to a disabled class (max size 0) gets a mapping error and
    falls back to WI, which waits for line 0 (mapped by another class).
    """
    r = wi_rig(pyocf_ctx)
    r.cache.configure_partition(part_id=CLS_OFF, name="off", max_size=0,
                                priority=1, cache_mode=CacheMode.WB)
    r.write(0, nblk=2, io_class=CLS_WT)
    th = hold_line0(r)
    pt_before = r.cores[0].get_stats()["req"]["wr_pt"]["value"]
    tw, d2, rw = submit_async(r, 0, 2, CLS_OFF, 102)
    wait_queued(r, 1)
    assert tw.is_alive()
    release(r, th, tw)

    assert "Inconsistent request" not in log_out(capfd)
    assert rw["err"] == 0
    assert core_blocks(r, 0, 2) == d2
    assert r.cores[0].get_stats()["req"]["wr_pt"]["value"] == pt_before + 1
    assert r.dirty_lines() == 0
    r.finish()
