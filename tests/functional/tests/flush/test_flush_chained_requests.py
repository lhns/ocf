#
# Copyright(c) 2026 Unvertical
# SPDX-License-Identifier: BSD-3-Clause
#

import pytest
from math import ceil

from pyocf.types.cache import Cache, CacheMode, CleaningPolicy
from pyocf.types.shared import CacheLineSize
from pyocf.types.core import Core
from pyocf.types.data import Data
from pyocf.types.io import IoDir, Sync
from pyocf.types.shared import SeqCutOffPolicy
from pyocf.types.shared import OcfError, OcfErrorCode
from pyocf.types.volume import ErrorDevice, RamVolume, TraceDevice, VOLUME_POISON
from pyocf.types.volume_core import CoreVolume
from pyocf.utils import Size as S


def _write(core, addr, data):
    vol = CoreVolume(core)
    vol.open()
    io = vol.new_io(core.cache.get_default_queue(), addr, len(data), IoDir.WRITE, 0, 0)
    io.set_data(Data.from_bytes(data), 0)
    ret = Sync(io).submit().results["err"]
    vol.close()
    assert ret == 0


# Lines of one sub-request when a flush portion has 4096 lines or fewer
SUB_REQUEST_LINES = 128


def _traced_core_volume(ctx, size, flushes):
    """RAM core volume that counts the flushes it receives in flushes[uuid]"""
    ctx.register_volume_type(TraceDevice)

    def trace(vol, io_type, rw, addr, nbytes, flags):
        if io_type == TraceDevice.IoType.Flush:
            flushes[vol.uuid] = flushes.get(vol.uuid, 0) + 1
        return True

    ram = RamVolume(size)
    return ram, TraceDevice(ram, trace_fcn=trace)


def _pattern(n, seed):
    return bytes((i * 7 + seed) % 251 for i in range(n))


@pytest.mark.parametrize("line_size", [CacheLineSize.LINE_4KiB, CacheLineSize.LINE_8KiB])
def test_flush_many_sub_requests(pyocf_ctx, line_size):
    """
    A cleaning order is split into sub-requests that run one after another,
    each ends with a flush of the core. Flush many more lines than one
    sub-request holds, from two cores: every sector reaches its core, nothing
    stays dirty, the core was flushed at least once per sub-request, and the
    cache is usable afterwards.

    The management flush portions start at 4 MiB of lines, so with these line
    sizes the first portion is 1024 or 512 lines, several sub-requests.
    """
    cache = Cache.start_on_device(
        RamVolume(S.from_MiB(64)), cache_mode=CacheMode.WB, cache_line_size=line_size
    )
    cache.set_cleaning_policy(CleaningPolicy.NOP)
    flushes = {}
    dev1, tdev1 = _traced_core_volume(pyocf_ctx, S.from_MiB(64), flushes)
    dev2 = RamVolume(S.from_MiB(64))
    tdev2 = TraceDevice(dev2, trace_fcn=tdev1.trace_fcn)
    core1 = Core.using_device(tdev1, name="core1")
    core2 = Core.using_device(tdev2, name="core2")
    cache.add_core(core1)
    cache.add_core(core2)
    core1.set_seq_cut_off_policy(SeqCutOffPolicy.NEVER)
    core2.set_seq_cut_off_policy(SeqCutOffPolicy.NEVER)

    # 12 MiB on core 1 and 4 MiB on core 2, in chunks that mix the cores
    chunk = S.from_MiB(1).B
    exp1 = bytearray([VOLUME_POISON]) * S.from_MiB(64).B
    exp2 = bytearray([VOLUME_POISON]) * S.from_MiB(64).B
    for i in range(12):
        d = _pattern(chunk, i)
        _write(core1, i * chunk, d)
        exp1[i * chunk:(i + 1) * chunk] = d
        if i % 3 == 0:
            d = _pattern(chunk, 100 + i)
            _write(core2, (i // 3) * chunk, d)
            exp2[(i // 3) * chunk:(i // 3 + 1) * chunk] = d

    assert cache.get_stats()["usage"]["dirty"]["value"] * 4096 == S.from_MiB(16).B

    cache.flush()

    assert cache.get_stats()["usage"]["dirty"]["value"] == 0
    assert dev1.get_bytes() == bytes(exp1)
    assert dev2.get_bytes() == bytes(exp2)

    # a lower bound: portions only split the lines further
    lines1 = S.from_MiB(12).B // int(line_size)
    lines2 = S.from_MiB(4).B // int(line_size)
    assert flushes[tdev1.uuid] >= ceil(lines1 / SUB_REQUEST_LINES) > 1
    assert flushes[tdev2.uuid] >= ceil(lines2 / SUB_REQUEST_LINES) > 1

    # rewrite after the flush and flush a single core
    d = _pattern(chunk, 77)
    _write(core1, 0, d)
    exp1[0:chunk] = d
    core1.flush()
    assert core1.get_stats()["usage"]["dirty"]["value"] == 0
    assert dev1.get_bytes() == bytes(exp1)


def test_flush_sub_line_ranges(pyocf_ctx):
    """
    Every other 4 KiB block of 16 KiB lines is dirty, so each line is cleaned
    with two core writes that are submitted after the line is unlocked. More
    lines than one sub-request holds: the first management flush portion is
    4 MiB of lines, 256 lines, so it has two sub-requests, and the core is
    flushed at least once per sub-request. Only the dirty blocks reach the core.
    """
    cache = Cache.start_on_device(
        RamVolume(S.from_MiB(64)), cache_mode=CacheMode.WB,
        cache_line_size=CacheLineSize.LINE_16KiB,
    )
    cache.set_cleaning_policy(CleaningPolicy.NOP)
    flushes = {}
    dev, tdev = _traced_core_volume(pyocf_ctx, S.from_MiB(64), flushes)
    core = Core.using_device(tdev)
    cache.add_core(core)
    core.set_seq_cut_off_policy(SeqCutOffPolicy.NEVER)

    blk = 4096
    exp = bytearray([VOLUME_POISON]) * S.from_MiB(64).B
    lines = 300
    total = lines * int(CacheLineSize.LINE_16KiB)
    for off in range(0, total, 2 * blk):
        d = _pattern(blk, off // blk)
        _write(core, off, d)
        exp[off:off + blk] = d

    cache.flush()

    assert cache.get_stats()["usage"]["dirty"]["value"] == 0
    assert dev.get_bytes() == bytes(exp)
    assert flushes[tdev.uuid] >= ceil(lines / SUB_REQUEST_LINES) > 1


def test_flush_core_error_in_later_sub_request(pyocf_ctx):
    """
    A core write fails in a later sub-request of a chained flush. The flush
    completes once, with an I/O error. The other sub-requests of the chain
    still run, the lines of the failed one stay dirty and a retry cleans them.
    """
    cache = Cache.start_on_device(RamVolume(S.from_MiB(64)), cache_mode=CacheMode.WB)
    cache.set_cleaning_policy(CleaningPolicy.NOP)
    ram = RamVolume(S.from_MiB(64))
    # 4 KiB lines are cleaned with one core write each, in order: the 600th
    # write is in the fifth sub-request of 128 lines
    fail_at = 600
    err_dev = ErrorDevice(ram, error_seq_no={IoDir.WRITE: fail_at, IoDir.READ: -1},
                          error_max_count=1, armed=False)
    core = Core.using_device(err_dev)
    cache.add_core(core)
    core.set_seq_cut_off_policy(SeqCutOffPolicy.NEVER)

    lines = 1024    # the first flush portion
    chunk = S.from_MiB(1).B
    exp = bytearray([VOLUME_POISON]) * S.from_MiB(64).B
    for i in range(lines * 4096 // chunk):
        d = _pattern(chunk, i)
        _write(core, i * chunk, d)
        exp[i * chunk:(i + 1) * chunk] = d
    assert cache.get_stats()["usage"]["dirty"]["value"] == lines

    err_dev.arm()
    with pytest.raises(OcfError) as e:
        cache.flush()
    assert e.value.error_code == OcfErrorCode.OCF_ERR_IO
    assert err_dev.error_triggered()

    # only the lines of the failed sub-request are left
    assert cache.get_stats()["usage"]["dirty"]["value"] == SUB_REQUEST_LINES

    err_dev.disarm()
    cache.flush()
    assert cache.get_stats()["usage"]["dirty"]["value"] == 0
    assert ram.get_bytes() == bytes(exp)
