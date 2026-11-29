#
# Copyright(c) 2022 Intel Corporation
# Copyright(c) 2026 Unvertical
# SPDX-License-Identifier: BSD-3-Clause
#
#
from ctypes import c_bool, c_int, c_int64, c_uint16, c_uint32, c_uint64, c_void_p

from .ocf import OcfLib


def get_metadata_segment_page_location(cache, segment):
    lib = OcfLib.getInstance()
    return int(lib.ocf_get_metadata_segment_start_page(cache, segment))


def get_metadata_segment_size(cache, segment):
    lib = OcfLib.getInstance()
    return int(lib.ocf_get_metadata_segment_page_count(cache, segment))


def get_metadata_segment_elems_count(cache, segment):
    lib = OcfLib.getInstance()
    return int(lib.ocf_get_metadata_segment_elems_count(cache, segment))


def get_metadata_segment_elems_per_page(cache, segment):
    lib = OcfLib.getInstance()
    return int(lib.ocf_get_metadata_segment_elems_per_page(cache, segment))


def get_metadata_segment_elem_size(cache, segment):
    lib = OcfLib.getInstance()
    return int(lib.ocf_get_metadata_segment_elem_size(cache, segment))


def get_metadata_segment_is_flapped(cache, segment):
    lib = OcfLib.getInstance()
    return bool(lib.ocf_get_metadata_segment_is_flapped(cache, segment))


def get_composite_volume_type_id():
    lib = OcfLib.getInstance()
    return int(lib.ocf_get_composite_volume_type_id_helper())

def is_block_size_4k():
    lib = OcfLib.getInstance()
    return bool(lib.ocf_is_block_size_4k())


# Cache line lock hooks for eviction tests, see c/helpers/eviction_helpers.c


def cline_hold(cache, line):
    """Hold the line's write lock; False if the lock or layout check failed"""
    return OcfLib.getInstance().ocf_test_cline_hold(cache, line) == 0


def cline_drop_hold(cache, line):
    """Drop a hold without waking waiters"""
    return OcfLib.getInstance().ocf_test_cline_drop_hold(cache, line) == 0


def cline_wake_waiters(cache, line):
    OcfLib.getInstance().ocf_test_cline_wake_waiters(cache, line)


def cline_has_waiters(cache, line):
    return bool(OcfLib.getInstance().ocf_test_cline_waiters(cache, line))


def cline_is_hot(cache, line):
    return bool(OcfLib.getInstance().ocf_test_cline_hot(cache, line))


def cline_lock_waiting(cache):
    """Number of requests waiting for cache line locks"""
    return int(OcfLib.getInstance().ocf_test_cline_lock_waiting(cache))


def lookup_cline(cache, core, core_line):
    """Cache line mapping the core line, or -1"""
    return int(OcfLib.getInstance().ocf_test_lookup_cline(cache, core.get_id(), core_line))


def lru_list_of(line):
    return int(OcfLib.getInstance().ocf_test_lru_list_of(line))


def part_max_size(cache, part_id):
    return int(OcfLib.getInstance().ocf_test_part_max_size(cache, part_id))


lib = OcfLib.getInstance()
for name, res, args in [
    ("ocf_test_cline_hold", c_int, [c_void_p, c_uint32]),
    ("ocf_test_cline_drop_hold", c_int, [c_void_p, c_uint32]),
    ("ocf_test_cline_wake_waiters", None, [c_void_p, c_uint32]),
    ("ocf_test_cline_waiters", c_bool, [c_void_p, c_uint32]),
    ("ocf_test_cline_hot", c_bool, [c_void_p, c_uint32]),
    ("ocf_test_cline_lock_waiting", c_uint32, [c_void_p]),
    ("ocf_test_lookup_cline", c_int64, [c_void_p, c_uint16, c_uint64]),
    ("ocf_test_lru_list_of", c_uint32, [c_uint32]),
    ("ocf_test_part_max_size", c_uint32, [c_void_p, c_uint16]),
]:
    getattr(lib, name).restype = res
    getattr(lib, name).argtypes = args
