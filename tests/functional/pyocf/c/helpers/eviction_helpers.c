/*
 * SPDX-License-Identifier: BSD-3-Clause
 */

/*
 * Test hooks that put a cache line in the state eviction sees in the window
 * between taking a victim's line lock and checking it for waiters: the line
 * lock is free to take, yet a request is queued on it. Nothing in OCF leaves a
 * line like that for longer (unlock hands the lock to the first waiter), so
 * the hooks fake it: hold the lock, let a request queue, then drop the hold
 * without waking the waiter.
 */

#include "ocf/ocf.h"
#include "../src/ocf/ocf_cache_priv.h"
#include "../src/ocf/ocf_space.h"
#include "../src/ocf/engine/engine_common.h"
#include "../src/ocf/metadata/metadata.h"
#include "../src/ocf/metadata/metadata_eviction_policy.h"
#include "../src/ocf/concurrency/ocf_concurrency.h"
#include "../src/ocf/utils/utils_alock.h"
#include "../src/ocf/utils/utils_user_part.h"
#include "eviction_helpers.h"

/* Leading members of struct ocf_alock (utils_alock.c, private). Checked at
 * runtime before use: the cache pointer and the lock byte must match. */
struct test_alock_head {
	struct {
		ocf_cache_t cache;
		env_mutex lock;
		env_atomic waiting;
	} __attribute__((__aligned__(64)));

	ocf_cache_line_t num_entries;
	env_atomic8 *access;
};

#define TEST_ACCESS_WR ((unsigned char)(-1))

static env_atomic8 *test_access(ocf_cache_t cache, uint32_t line)
{
	struct test_alock_head *h =
		(void *)ocf_cache_line_concurrency(cache);

	if (h->cache != cache || line >= h->num_entries)
		return NULL;
	return &h->access[line];
}

/* Take the line's write lock as a stand-in for eviction; 0 on success */
int ocf_test_cline_hold(ocf_cache_t cache, uint32_t line)
{
	struct ocf_alock *c = ocf_cache_line_concurrency(cache);
	env_atomic8 *a = test_access(cache, line);

	if (!a || !ocf_alock_trylock_entry_wr(c, line))
		return -1;
	if (env_atomic8_read(a) != TEST_ACCESS_WR) {
		ocf_alock_unlock_one_wr(c, line);
		return -1;
	}
	return 0;
}

/* Drop a hold taken by ocf_test_cline_hold, leaving any waiters queued */
int ocf_test_cline_drop_hold(ocf_cache_t cache, uint32_t line)
{
	env_atomic8 *a = test_access(cache, line);

	if (!a || env_atomic8_read(a) != TEST_ACCESS_WR)
		return -1;
	env_atomic8_set(a, 0);
	return 0;
}

/* Safety valve: if waiters are left on a free line, take the lock and
 * release it the regular way, which grants it to them */
void ocf_test_cline_wake_waiters(ocf_cache_t cache, uint32_t line)
{
	struct ocf_alock *c = ocf_cache_line_concurrency(cache);

	if (ocf_cache_line_are_waiters(c, line) &&
			ocf_alock_trylock_entry_wr(c, line))
		ocf_alock_unlock_one_wr(c, line);
}

bool ocf_test_cline_waiters(ocf_cache_t cache, uint32_t line)
{
	return ocf_cache_line_are_waiters(ocf_cache_line_concurrency(cache),
			line);
}

bool ocf_test_cline_hot(ocf_cache_t cache, uint32_t line)
{
	return ocf_metadata_get_lru(cache, line)->hot;
}

/* Cache line mapping (core_id, core_line), or -1 */
int64_t ocf_test_lookup_cline(ocf_cache_t cache, ocf_core_id_t core_id,
		uint64_t core_line)
{
	struct ocf_map_info entry;

	ocf_engine_lookup_map_entry(cache, &entry, core_id, core_line);
	if (entry.status != LOOKUP_HIT)
		return -1;
	return entry.coll_idx;
}

uint32_t ocf_test_lru_list_of(uint32_t line)
{
	return OCF_LRU_GET_LIST_INDEX(line);
}

uint32_t ocf_test_part_max_size(ocf_cache_t cache, ocf_part_id_t part_id)
{
	return ocf_user_part_get_max_size(cache, &cache->user_parts[part_id]);
}

/* Requests waiting for cache line locks */
uint32_t ocf_test_cline_lock_waiting(ocf_cache_t cache)
{
	return ocf_alock_waitlist_count(ocf_cache_line_concurrency(cache));
}

#include "../src/ocf/metadata/metadata_core.h"
#include "../src/ocf/metadata/metadata_status.h"

/* Raw lock byte of the line (0 idle, 1-254 readers, 255 writer), or -1 */
int ocf_test_cline_lock_state(ocf_cache_t cache, uint32_t line)
{
	env_atomic8 *a = test_access(cache, line);

	return a ? (int)env_atomic8_read(a) : -1;
}

void ocf_test_scan_lines(ocf_cache_t cache, ocf_core_id_t core_id,
		struct ocf_test_scan *out)
{
	struct ocf_alock *c = ocf_cache_line_concurrency(cache);
	uint32_t n = ocf_metadata_collision_table_entries(cache);
	uint32_t line;

	memset(out, 0, sizeof(*out));
	out->lines = n;

	for (line = 0; line < n; line++) {
		ocf_core_id_t cid;
		uint64_t core_line;
		env_atomic8 *a = test_access(cache, line);

		if (a && env_atomic8_read(a))
			out->busy++;
		if (ocf_cache_line_are_waiters(c, line))
			out->waiters++;

		ocf_metadata_get_core_info(cache, line, &cid, &core_line);
		if (cid != core_id)
			continue;

		out->mapped++;
		if (metadata_test_valid_any(cache, line))
			out->mapped_valid++;
		else
			out->mapped_invalid++;
		if (metadata_test_dirty(cache, line))
			out->mapped_dirty++;
	}
}

int ocf_test_line_bits(ocf_cache_t cache, uint32_t line, uint8_t *valid,
		uint8_t *dirty)
{
	int i, n = ocf_line_end_block(cache) + 1;

	for (i = 0; i < n; i++) {
		valid[i] = metadata_test_valid_sec(cache, line, i, i);
		dirty[i] = ocf_metadata_test_dirty(cache, line, i, i, true);
	}
	return n;
}
