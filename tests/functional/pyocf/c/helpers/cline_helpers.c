/*
 * Copyright(c) 2026 Unvertical
 * SPDX-License-Identifier: BSD-3-Clause
 */

#include "ocf/ocf.h"
#include "../src/ocf/ocf_cache_priv.h"
#include "../src/ocf/engine/engine_common.h"
#include "../src/ocf/metadata/metadata.h"
#include "../src/ocf/concurrency/ocf_concurrency.h"
#include "../src/ocf/utils/utils_cache_line.h"

/*
 * Test hook: remap the cache line that holds (core_id, core_line) to
 * new_core_line, as eviction does (invalidate, remove from collision, add
 * for the new core line). Only for a line that has lock waiters, so that
 * the invalidation leaves it mapped. Returns the cache line or -1.
 */
int64_t ocf_test_remap_waited_cline(ocf_cache_t cache, ocf_core_id_t core_id,
		uint64_t core_line, uint64_t new_core_line)
{
	struct ocf_alock *c = ocf_cache_line_concurrency(cache);
	struct ocf_map_info entry;
	ocf_cache_line_t line;
	int64_t ret = -1;

	ocf_metadata_start_exclusive_access(&cache->metadata.lock);

	ocf_engine_lookup_map_entry(cache, &entry, core_id, core_line);
	if (entry.status != LOOKUP_HIT)
		goto out;
	line = entry.coll_idx;
	if (!ocf_cache_line_are_waiters(c, line))
		goto out;

	set_cache_line_invalid_no_flush(cache, 0, ocf_line_end_block(cache),
			line);
	ocf_metadata_remove_from_collision(cache, line,
			ocf_metadata_get_partition_id(cache, line));
	ocf_metadata_add_to_collision(cache, core_id, new_core_line,
			ocf_metadata_hash_func(cache, new_core_line, core_id),
			line);
	ret = line;
out:
	ocf_metadata_end_exclusive_access(&cache->metadata.lock);
	return ret;
}

/* Core line a cache line maps, or -1 if it maps none */
int64_t ocf_test_cline_core_line(ocf_cache_t cache, uint32_t line,
		ocf_core_id_t core_id)
{
	ocf_core_id_t id;
	uint64_t core_line;

	ocf_metadata_get_core_info(cache, line, &id, &core_line);
	return id == core_id ? (int64_t)core_line : -1;
}
