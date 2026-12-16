#
# Copyright(c) 2026 Unvertical
# SPDX-License-Identifier: BSD-3-Clause
#

import pytest

from pyocf.types.cache import Cache, CacheMode, CleaningPolicy
from pyocf.types.shared import CacheLineSize
from pyocf.types.core import Core
from pyocf.types.data import Data
from pyocf.types.io import IoDir, Sync
from pyocf.types.shared import SeqCutOffPolicy
from pyocf.types.volume import RamVolume, VOLUME_POISON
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


def _pattern(n, seed):
    return bytes((i * 7 + seed) % 251 for i in range(n))


@pytest.mark.parametrize("line_size", [CacheLineSize.LINE_4KiB, CacheLineSize.LINE_64KiB])
def test_flush_many_sub_requests(pyocf_ctx, line_size):
    """
    A cleaning order is split into sub-requests that run one after another.
    Flush more lines than one sub-request holds, from two cores: every sector
    reaches its core, nothing stays dirty, the cache is usable afterwards.
    """
    cache = Cache.start_on_device(
        RamVolume(S.from_MiB(64)), cache_mode=CacheMode.WB, cache_line_size=line_size
    )
    cache.set_cleaning_policy(CleaningPolicy.NOP)
    dev1, dev2 = RamVolume(S.from_MiB(64)), RamVolume(S.from_MiB(64))
    core1 = Core.using_device(dev1, name="core1")
    core2 = Core.using_device(dev2, name="core2")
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

    # rewrite after the flush and flush a single core
    d = _pattern(chunk, 77)
    _write(core1, 0, d)
    exp1[0:chunk] = d
    core1.flush()
    assert core1.get_stats()["usage"]["dirty"]["value"] == 0
    assert dev1.get_bytes() == bytes(exp1)


def test_flush_sub_line_ranges(pyocf_ctx):
    """
    Every other 4 KiB block of 64 KiB lines is dirty, so each line is cleaned
    with several core writes that are submitted after the line is unlocked.
    More lines than one sub-request holds. Only the dirty blocks reach the core.
    """
    cache = Cache.start_on_device(
        RamVolume(S.from_MiB(64)), cache_mode=CacheMode.WB,
        cache_line_size=CacheLineSize.LINE_64KiB,
    )
    cache.set_cleaning_policy(CleaningPolicy.NOP)
    dev = RamVolume(S.from_MiB(64))
    core = Core.using_device(dev)
    cache.add_core(core)
    core.set_seq_cut_off_policy(SeqCutOffPolicy.NEVER)

    blk = 4096
    exp = bytearray([VOLUME_POISON]) * S.from_MiB(64).B
    total = S.from_MiB(10).B     # 160 lines, more than the 128 of a sub-request
    for off in range(0, total, 2 * blk):
        d = _pattern(blk, off // blk)
        _write(core, off, d)
        exp[off:off + blk] = d

    cache.flush()

    assert cache.get_stats()["usage"]["dirty"]["value"] == 0
    assert dev.get_bytes() == bytes(exp)
