#
# Copyright(c) 2026 Unvertical
# SPDX-License-Identifier: BSD-3-Clause
#

import pytest

from pyocf.types.cache import Cache, CacheMode, ReadPromotion, SeqCutOffPolicy
from pyocf.types.core import Core
from pyocf.types.data import Data, DataSeek
from pyocf.types.io import IoDir
from pyocf.types.shared import CacheLineSize, OcfError
from pyocf.types.volume import RamVolume
from pyocf.types.volume_core import CoreVolume
from pyocf.utils import Size

CLS = 1


def setup(cache_mode, read_promotion, cls=CacheLineSize.LINE_64KiB):
    cache_device = RamVolume(Size.from_MiB(50))
    core_device = RamVolume(Size.from_MiB(50))
    cache = Cache.start_on_device(cache_device, cache_mode=cache_mode, cache_line_size=cls)
    core = Core.using_device(core_device)
    cache.add_core(core)
    cache.set_seq_cut_off_policy(SeqCutOffPolicy.NEVER)
    cache.configure_partition(
        part_id=CLS, name="cls", max_size=100, priority=1, read_promotion=read_promotion
    )
    vol = CoreVolume(core)
    vol.open()
    return cache, cache_device, core_device, vol, cache.get_default_queue()


def fill(dev, queue, addr, size, ch):
    d = Data(size)
    d.seek(DataSeek.BEGIN, 0)
    d.write(ch * size, size)
    dev.sync_io(queue, addr, d, IoDir.WRITE)


def write(vol, queue, addr, size, ch):
    d = Data(size)
    d.write(ch * size, size)
    vol.sync_io(queue, addr, d, IoDir.WRITE, io_class=CLS)


def read_bytes(vol, queue, addr, size):
    return vol.read_sync(queue, addr, size, io_class=CLS)


def occupancy(cache):
    return cache.get_ioclass_stats(CLS)["usage"]["occupancy"]["value"]


def req(cache):
    return cache.get_ioclass_stats(CLS)["req"]


@pytest.mark.parametrize("cache_mode", [CacheMode.WT, CacheMode.WA, CacheMode.WI])
def test_never_cold_read_is_pass_through(pyocf_ctx, cache_mode):
    """A cold read of a `never` class maps nothing and writes nothing to the cache."""
    cache, cache_device, core_device, vol, queue = setup(cache_mode, ReadPromotion.NEVER)
    CL = cache.cache_line_size
    fill(core_device, queue, 0, 4 * CL, b"A")
    cache_device.reset_stats()

    # unaligned 8 KiB reads across 4 lines, as BlueStore issues them
    for off in range(4096, 3 * CL, 8192):
        assert read_bytes(vol, queue, off, 8192) == b"A" * 8192

    assert occupancy(cache) == 0
    assert cache_device.get_stats()[IoDir.WRITE] == 0
    r = req(cache)
    assert r["rd_pt"]["value"] > 0
    assert r["rd_full_misses"]["value"] == 0
    assert r["rd_partial_misses"]["value"] == 0


def test_always_cold_read_promotes(pyocf_ctx):
    """Default behaviour is unchanged: a cold read maps and backfills."""
    cache, cache_device, core_device, vol, queue = setup(CacheMode.WT, ReadPromotion.ALWAYS)
    CL = cache.cache_line_size
    fill(core_device, queue, 0, CL, b"A")
    cache_device.reset_stats()

    assert read_bytes(vol, queue, 0, 8192) == b"A" * 8192

    assert occupancy(cache) > 0
    assert cache_device.get_stats()[IoDir.WRITE] > 0
    assert req(cache)["rd_pt"]["value"] == 0


def test_never_write_promotes_and_read_hits(pyocf_ctx):
    """Writes ignore the attribute; a read of written data is a full hit from the cache."""
    cache, cache_device, core_device, vol, queue = setup(CacheMode.WT, ReadPromotion.NEVER)
    CL = cache.cache_line_size
    write(vol, queue, 0, 8192, b"B")
    assert occupancy(cache) > 0

    cache_device.reset_stats()
    core_device.reset_stats()
    assert read_bytes(vol, queue, 0, 8192) == b"B" * 8192
    assert cache_device.get_stats()[IoDir.READ] == 1
    assert core_device.get_stats()[IoDir.READ] == 0
    assert req(cache)["rd_hits"]["value"] == 1


def test_never_partial_hit_on_written_line(pyocf_ctx):
    """A read covering a line that a write only partly filled is served pass-through
    from the core (clean, so the core holds the same data), with no backfill."""
    cache, cache_device, core_device, vol, queue = setup(CacheMode.WT, ReadPromotion.NEVER)
    CL = cache.cache_line_size
    fill(core_device, queue, 0, CL, b"A")
    write(vol, queue, 0, CL // 2, b"B")
    occ = occupancy(cache)

    cache_device.reset_stats()
    data = read_bytes(vol, queue, 0, CL)
    assert data[: CL // 2] == b"B" * (CL // 2)
    assert data[CL // 2 :] == b"A" * (CL // 2)
    assert cache_device.get_stats()[IoDir.WRITE] == 0
    assert occupancy(cache) == occ
    assert req(cache)["rd_pt"]["value"] == 1

    # the invalid half stays a miss: read it again, still pass-through
    assert read_bytes(vol, queue, CL // 2, CL // 2) == b"A" * (CL // 2)
    assert req(cache)["rd_pt"]["value"] == 2


@pytest.mark.parametrize("read_promotion", ReadPromotion)
def test_wb_dirty_partial_hit(pyocf_ctx, read_promotion):
    """On a wb class, a partial-hit read touching dirty data keeps today's path under
    both settings (the read engine cleans the dirty line first, then reads): same data,
    same core writes, not counted as pass-through."""
    cache, cache_device, core_device, vol, queue = setup(CacheMode.WB, read_promotion)
    CL = cache.cache_line_size
    fill(core_device, queue, 0, 2 * CL, b"A")
    write(vol, queue, 0, CL // 2, b"B")
    assert cache.get_stats()["usage"]["dirty"]["value"] > 0

    core_device.reset_stats()
    data = read_bytes(vol, queue, 0, CL)
    assert data[: CL // 2] == b"B" * (CL // 2)
    assert data[CL // 2 :] == b"A" * (CL // 2)
    assert core_device.get_stats()[IoDir.WRITE] == 1  # the clean of the dirty half
    assert req(cache)["rd_pt"]["value"] == 0

    # a clean cold line of the same wb class goes pass-through only under never
    cache_device.reset_stats()
    core_device.reset_stats()
    assert read_bytes(vol, queue, CL, 8192) == b"A" * 8192
    never = read_promotion == ReadPromotion.NEVER
    assert (cache_device.get_stats()[IoDir.WRITE] == 0) == never
    assert req(cache)["rd_pt"]["value"] == (1 if never else 0)
    assert core_device.get_stats()[IoDir.WRITE] == 0


def test_never_other_class_unaffected(pyocf_ctx):
    """The attribute is per class: class 0 keeps promoting."""
    cache, cache_device, core_device, vol, queue = setup(CacheMode.WT, ReadPromotion.NEVER)
    CL = cache.cache_line_size
    fill(core_device, queue, 0, CL, b"A")
    vol.read_sync(queue, 0, 8192, io_class=0)
    assert cache.get_ioclass_stats(0)["usage"]["occupancy"]["value"] > 0


def test_read_promotion_persists(pyocf_ctx):
    cache_device = RamVolume(Size.from_MiB(50))
    core_device = RamVolume(Size.from_MiB(50))
    cache = Cache.start_on_device(cache_device, cache_mode=CacheMode.WT)
    cache.add_core(Core.using_device(core_device))
    cache.configure_partition(
        part_id=CLS, name="cls", max_size=100, priority=1, read_promotion=ReadPromotion.NEVER
    )
    cache.configure_partition(part_id=2, name="other", max_size=100, priority=2)
    assert cache.get_partition_info(CLS)["_read_promotion"] == ReadPromotion.NEVER
    cache.stop()

    cache = Cache.load_from_device(cache_device)
    assert cache.get_partition_info(CLS)["_read_promotion"] == ReadPromotion.NEVER
    assert cache.get_partition_info(2)["_read_promotion"] == ReadPromotion.ALWAYS
    assert cache.get_partition_info(0)["_read_promotion"] == ReadPromotion.ALWAYS


def test_read_promotion_invalid(pyocf_ctx):
    cache_device = RamVolume(Size.from_MiB(50))
    cache = Cache.start_on_device(cache_device, cache_mode=CacheMode.WT)
    with pytest.raises(OcfError):
        cache.configure_partition(
            part_id=CLS, name="cls", max_size=100, priority=1, read_promotion=2
        )
    assert cache.get_partition_info(0)["_read_promotion"] == ReadPromotion.ALWAYS
