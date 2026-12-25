/*
 * Copyright(c) 2012-2022 Intel Corporation
 * Copyright(c) 2024 Huawei Technologies
 * Copyright(c) 2026 Unvertical
 * SPDX-License-Identifier: BSD-3-Clause
 */

#include "ocf/ocf.h"
#include "../ocf_priv.h"
#include "../ocf_cache_priv.h"
#include "../ocf_queue_priv.h"
#include "engine_common.h"
#define OCF_ENGINE_DEBUG_IO_NAME "common"
#include "engine_debug.h"
#include "../utils/utils_cache_line.h"
#include "../ocf_request.h"
#include "../utils/utils_cleaner.h"
#include "../utils/utils_user_part.h"
#include "../metadata/metadata.h"
#include "../ocf_space.h"
#include "../promotion/promotion.h"
#include "../concurrency/ocf_concurrency.h"

void ocf_engine_error(struct ocf_request *req,
		bool stop_cache, const char *msg)
{
	struct ocf_cache *cache = req->cache;

	if (stop_cache)
		env_bit_clear(ocf_cache_state_running, &cache->cache_state);

	if (ocf_cache_log_rl(cache)) {
		ocf_core_log(req->core, log_err,
				"%s addr: %" ENV_PRIu64 ", bytes: %u\n", msg,
				req->addr, req->bytes);
	}
}

void ocf_engine_lookup_map_entry(struct ocf_cache *cache,
		struct ocf_map_info *entry, ocf_core_id_t core_id,
		uint64_t core_line)
{
	ocf_cache_line_t line;
	ocf_cache_line_t hash;

	hash = ocf_metadata_hash_func(cache, core_line, core_id);

	/* Initially assume that we have cache miss.
	 * Hash points to proper bucket.
	 */
	entry->hash = hash;
	entry->status = LOOKUP_MISS;
	entry->coll_idx = cache->device->collision_table_entries;
	entry->core_line = core_line;
	entry->core_id = core_id;

	line = ocf_metadata_get_hash(cache, hash);

	while (line != cache->device->collision_table_entries) {
		ocf_core_id_t curr_core_id;
		uint64_t curr_core_line;

		ocf_metadata_get_core_info(cache, line, &curr_core_id,
				&curr_core_line);

		if (core_id == curr_core_id && curr_core_line == core_line) {
			entry->coll_idx = line;
			entry->status = LOOKUP_HIT;
			break;
		}

		line = ocf_metadata_get_collision_next(cache, line);
	}
}

static inline int _ocf_engine_check_map_entry(struct ocf_cache *cache,
		struct ocf_map_info *entry, ocf_core_id_t core_id)
{
	ocf_core_id_t _core_id;
	uint64_t _core_line;

	if (entry->status == LOOKUP_MISS)
		return 0;

	ENV_BUG_ON(entry->coll_idx >= cache->device->collision_table_entries);

	ocf_metadata_get_core_info(cache, entry->coll_idx, &_core_id,
			&_core_line);

	if (core_id == _core_id && _core_line == entry->core_line)
		return 0;
	else
		return -1;
}

/* Returns true if core lines on index 'entry' and 'entry + 1' within the request
 * are physically contiguous.
 */
static inline bool ocf_engine_clines_phys_cont(struct ocf_request *req,
		uint32_t entry)
{
	struct ocf_map_info *entry1, *entry2;
	ocf_cache_line_t phys1, phys2;

	entry1 = &req->map[entry];
	entry2 = &req->map[entry + 1];

	if (entry1->status == LOOKUP_MISS || entry2->status == LOOKUP_MISS)
		return false;

	phys1 = entry1->coll_idx;
	phys2 = entry2->coll_idx;

	return phys1 < phys2 && phys1 + 1 == phys2;
}

void ocf_engine_patch_req_info(struct ocf_cache *cache,
		struct ocf_request *req, uint32_t idx)
{
	struct ocf_map_info *entry = &req->map[idx];

	ENV_BUG_ON(entry->status != LOOKUP_REMAPPED);

	req->info.insert_no++;

	if (idx > 0 && ocf_engine_clines_phys_cont(req, idx - 1))
		req->info.seq_no++;
	if (idx + 1 < req->core_line_count &&
			ocf_engine_clines_phys_cont(req, idx)) {
		req->info.seq_no++;
	}
}

static void ocf_engine_update_req_info(struct ocf_cache *cache,
		struct ocf_request *req, uint32_t idx)
{
	uint8_t start_block = 0;
	uint8_t end_block = ocf_line_end_block(cache);
	struct ocf_map_info *entry = &(req->map[idx]);

	start_block = ocf_map_line_start_block(req, idx);
	end_block = ocf_map_line_end_block(req, idx);

	ENV_BUG_ON(entry->status != LOOKUP_HIT &&
			entry->status != LOOKUP_MISS &&
			entry->status != LOOKUP_REMAPPED &&
			entry->status != LOOKUP_HIT_INVALID);

	/* Handle return value */
	if (entry->status == LOOKUP_HIT ||
			entry->status == LOOKUP_HIT_INVALID) {
		if (metadata_test_valid_sec(cache, entry->coll_idx,
				start_block, end_block)) {
			req->info.hit_no++;
			entry->status = LOOKUP_HIT;
		} else {
			req->info.invalid_no++;
			entry->status = LOOKUP_HIT_INVALID;
		}

		/* Check request is dirty */
		if (metadata_test_dirty(cache, entry->coll_idx)) {
			req->info.dirty_any++;

			/* Check if cache line is fully dirty */
			if (metadata_test_dirty_all_sec(cache, entry->coll_idx,
				start_block, end_block))
				req->info.dirty_all++;
		}
	}

	if (entry->status == LOOKUP_HIT ||
			entry->status == LOOKUP_HIT_INVALID ||
			entry->status == LOOKUP_REMAPPED) {
		if (req->part_id != ocf_metadata_get_partition_id(cache,
				entry->coll_idx)) {
			/*
			 * Need to move this cache line into other partition
			 */
			entry->re_part = true;
			req->info.re_part_no++;
		}
	}


	if (entry->status == LOOKUP_REMAPPED)
		req->info.insert_no++;

	/* Check if cache hit is sequential */
	if (idx > 0 && ocf_engine_clines_phys_cont(req, idx - 1))
		req->info.seq_no++;
}

void ocf_engine_set_hot(struct ocf_request *req)
{
	struct ocf_cache *cache = req->cache;
	struct ocf_map_info *entry;
	uint8_t status;
	unsigned i;

	if (req->info.hit_no == 0 && req->info.invalid_no == 0) {
		/* no previously mapped clines */
		return;
	}

	for (i = 0; i < req->core_line_count; i++) {
		entry = &(req->map[i]);
		status = entry->status;

		if (status == LOOKUP_HIT || status == LOOKUP_HIT_INVALID) {
			/* Update eviction (LRU) */
			ocf_lru_hot_cline(cache, entry->coll_idx);
		}
	}
}

void ocf_engine_lookup(struct ocf_request *req)
{
	uint32_t i;
	uint64_t core_line;

	struct ocf_cache *cache = req->cache;
	ocf_core_id_t core_id = ocf_core_get_id(req->core);

	OCF_DEBUG_TRACE(req->cache);

	ocf_req_clear_info(req);

	for (i = 0, core_line = req->core_line_first;
			core_line <= req->core_line_last; core_line++, i++) {

		struct ocf_map_info *entry = &(req->map[i]);

		ocf_engine_lookup_map_entry(cache, entry, core_id,
				core_line);

		/*
		 * The flag could have been set on the previous lookup, but
		 * cache line might be remapped in the meantime.
		 */
		entry->re_part = false;

		if (entry->status != LOOKUP_HIT) {
			/* There is miss then lookup for next map entry */
			OCF_DEBUG_PARAM(cache, "Miss, core line = %llu",
					entry->core_line);
			continue;
		}

		OCF_DEBUG_PARAM(cache, "Hit, cache line %u, core line = %llu",
				entry->coll_idx, entry->core_line);

		ocf_engine_update_req_info(cache, req, i);
	}

	OCF_DEBUG_PARAM(cache, "Sequential - %s", ocf_engine_is_sequential(req)
			? "Yes" : "No");
}
void ocf_engine_traverse(struct ocf_request *req)
{
	ocf_engine_lookup(req);
	ocf_engine_set_hot(req);
}

int ocf_engine_check(struct ocf_request *req)
{
	int result = 0;
	uint32_t i;
	uint64_t core_line;

	struct ocf_cache *cache = req->cache;
	ocf_core_id_t core_id = ocf_core_get_id(req->core);

	OCF_DEBUG_TRACE(req->cache);

	ocf_req_clear_info(req);

	for (i = 0, core_line = req->core_line_first;
			core_line <= req->core_line_last; core_line++, i++) {

		struct ocf_map_info *entry = &(req->map[i]);
		/*
		 * The flag could have been set on the previous traverse, but
		 * cache line might be remapped in the meantime.
		 */
		entry->re_part = false;

		if (entry->status == LOOKUP_MISS) {
			continue;
		}

		if (_ocf_engine_check_map_entry(cache, entry, core_id)) {
			/* Mapping is invalid */
			entry->invalid = true;

			OCF_DEBUG_PARAM(cache, "Invalid, Cache line %u",
					entry->coll_idx);

			result = -1;
		} else {
			entry->invalid = false;

			OCF_DEBUG_PARAM(cache, "Valid, Cache line %u",
					entry->coll_idx);

			ocf_engine_update_req_info(cache, req, i);
		}
	}

	OCF_DEBUG_PARAM(cache, "Sequential - %s", ocf_engine_is_sequential(req)
			? "Yes" : "No");

	return result;
}

void ocf_map_cache_line(struct ocf_request *req,
		unsigned int idx, ocf_cache_line_t cache_line)
{
	ocf_cache_t cache = req->cache;
	ocf_core_id_t core_id = ocf_core_get_id(req->core);
	unsigned int hash_index = req->map[idx].hash;
	uint64_t core_line = req->core_line_first + idx;

	/* Add the block to the corresponding collision list */
	ocf_metadata_start_collision_shared_access(cache, cache_line);
	ocf_metadata_add_to_collision(cache, core_id, core_line, hash_index,
			cache_line);
	ocf_metadata_end_collision_shared_access(cache, cache_line);

	/* Update dirty cache-block list */

	ocf_cleaning_init_cache_block(cache, cache_line);

	req->map[idx].coll_idx = cache_line;
}


static void ocf_engine_map_hndl_error(struct ocf_cache *cache,
		struct ocf_request *req)
{
	uint32_t i;
	struct ocf_map_info *entry;
	struct ocf_alock *alock = ocf_cache_line_concurrency(req->cache);

	for (i = 0; i < req->core_line_count; i++) {
		entry = &(req->map[i]);

		switch (entry->status) {
		case LOOKUP_HIT:
		case LOOKUP_HIT_INVALID:
		case LOOKUP_MISS:
			break;

		case LOOKUP_REMAPPED:
			OCF_DEBUG_RQ(req, "Canceling cache line %u",
					entry->coll_idx);

			entry->status = LOOKUP_MISS;

			ocf_metadata_start_collision_shared_access(cache,
					entry->coll_idx);

			set_cache_line_invalid_no_flush(cache, 0,
					ocf_line_end_block(cache),
					entry->coll_idx);

			ocf_metadata_end_collision_shared_access(cache,
					entry->coll_idx);

			ocf_alock_mark_index_locked(alock, req, i, false);

			ocf_cache_line_unlock_wr(alock, entry->coll_idx);
			break;

		default:
			ENV_BUG();
			break;
		}
	}
}

static void _ocf_engine_clean_end(void *private_data, int error)
{
	struct ocf_request *req = private_data;

	if (error) {
		OCF_DEBUG_RQ(req, "Cleaning ERROR");
		req->error |= error;

		/* End request and do not processing */
		ocf_req_unlock(ocf_cache_line_concurrency(req->cache),
				req);

		/* Complete request */
		req->complete(req, error);

		/* Release OCF request */
		ocf_req_put(req);
	} else {
		req->info.dirty_any = 0;
		req->info.dirty_all = 0;
		ocf_queue_push_req(req,
				OCF_QUEUE_ALLOW_SYNC | OCF_QUEUE_PRIO_HIGH);
	}
}

static void ocf_engine_remap(struct ocf_request *req)
{
	int status;

	status = ocf_space_managment_remap_do(req);
	if (status == LOOKUP_MISS) {
		/* mark error */
		ocf_req_set_mapping_error(req);

		/* request cleaning */
		ocf_req_set_cleaning_required(req);

		/* unmap inserted and replaced cachelines */
		ocf_engine_map_hndl_error(req->cache, req);

		/* unlock cachelines locked during remapping */
		ocf_req_unlock(ocf_cache_line_concurrency(req->cache),
				req);
	}

	return;
}

/*
 * Shared read-miss lock: a read miss whose lines are all mapped (some just by
 * this request) and clean, and need no partition move, takes the line locks in
 * the shared-miss class (OCF_ALOCK_RD_MISS). Misses share a line with each
 * other; writes still take the exclusive lock, so none can land between the
 * core read and the valid-bit update, and eviction cannot take a held line.
 * Cache hits (OCF_READ) are excluded too: a backfill rewrites already valid
 * sectors (partial hit, overlapping misses), and if that cache write fails
 * after changing them, a hit must not have read them. Dirty lines must be
 * cleaned first, which stays under the exclusive lock. pt classes never get
 * here (ocf_read_pt). Not on atomic cache volumes: the shared exits do not
 * flush metadata as ocf_engine_invalidate() does there.
 */
static bool ocf_engine_shared_read_miss(struct ocf_request *req)
{
	return req->rw == OCF_READ && !ocf_engine_is_hit(req) &&
		!req->info.dirty_any && !ocf_engine_needs_repart(req) &&
		!ocf_volume_is_atomic(&req->cache->device->volume);
}

/* Lines mapped by this request come write locked from eviction or the free
 * list (ocf_lru_req_clines). Downgrade them in place: released, an idle and
 * never valid line could be evicted before the request relocks it.
 */
static void ocf_engine_downgrade_remapped(struct ocf_request *req)
{
	struct ocf_alock *c = ocf_cache_line_concurrency(req->cache);
	uint32_t i;

	for (i = 0; i < req->core_line_count; i++) {
		if (req->map[i].status == LOOKUP_REMAPPED) {
			ocf_alock_downgrade_one_wr_to_rd_miss(c,
					req->map[i].coll_idx);
		}
	}
}

/*
 * The shared-miss lock could not be taken (waiter allocation failed). Lines
 * this request mapped are held from eviction and were downgraded: unmap them,
 * as ocf_engine_map_hndl_error() does for a failed mapping, and release them,
 * so the request can go pass-through with nothing held. Caller holds the hash
 * bucket write lock (only the mapping path has LOOKUP_REMAPPED lines); nobody
 * else can look these lines up, so none has waiters.
 */
static void ocf_engine_shared_miss_lock_error(struct ocf_request *req)
{
	struct ocf_cache *cache = req->cache;
	struct ocf_alock *c = ocf_cache_line_concurrency(cache);
	ocf_cache_line_t line;
	uint32_t i;

	for (i = 0; i < req->core_line_count; i++) {
		if (req->map[i].status != LOOKUP_REMAPPED)
			continue;

		line = req->map[i].coll_idx;
		req->map[i].status = LOOKUP_MISS;

		ocf_metadata_start_collision_shared_access(cache, line);
		set_cache_line_invalid_no_flush(cache, 0,
				ocf_line_end_block(cache), line);
		ocf_metadata_end_collision_shared_access(cache, line);

		if (ocf_alock_is_index_locked(c, req, i)) {
			ocf_alock_unlock_one_rd(c, line);
			ocf_alock_mark_index_locked(c, req, i, false);
		}
	}

	req->shared_miss = false;
}

/* Clear the valid bits of the request's range, as ocf_engine_invalidate()
 * does, but keep the lines mapped: other shared holders may still backfill
 * into them. Caller holds the request's hash bucket write lock.
 */
static void ocf_engine_shared_miss_purge(struct ocf_request *req)
{
	struct ocf_cache *cache = req->cache;
	ocf_cache_line_t line;
	uint32_t i;

	for (i = 0; i < req->core_line_count; i++) {
		if (req->map[i].status == LOOKUP_MISS)
			continue;

		line = req->map[i].coll_idx;

		/* Cannot happen: making a line dirty takes the exclusive
		 * lock. Never drop data not yet on the core.
		 */
		if (metadata_test_dirty(cache, line))
			continue;

		ocf_metadata_start_collision_shared_access(cache, line);
		set_cache_line_invalid_keep_mapped(cache,
				ocf_map_line_start_block(req, i),
				ocf_map_line_end_block(req, i), req, i);
		ocf_metadata_end_collision_shared_access(cache, line);
	}
}

/* Set valid bits only on the lines this request's backfill wrote. A line it
 * found fully valid (LOOKUP_HIT) is not written (_ocf_backfill_do), and its
 * sectors may since have been purged by another shared miss whose failed cache
 * write left them indeterminate. Caller holds the hash bucket write lock.
 */
static void ocf_engine_shared_miss_set_valid(struct ocf_request *req)
{
	struct ocf_cache *cache = req->cache;
	ocf_cache_line_t line;
	uint32_t i;

	for (i = 0; i < req->core_line_count; i++) {
		ENV_BUG_ON(req->map[i].status == LOOKUP_MISS);

		if (req->map[i].status == LOOKUP_HIT)
			continue;

		line = req->map[i].coll_idx;
		ocf_metadata_start_collision_shared_access(cache, line);
		set_cache_line_valid(cache, ocf_map_line_start_block(req, i),
				ocf_map_line_end_block(req, i), req, i);
		ocf_metadata_end_collision_shared_access(cache, line);
	}
}

/*
 * Release a shared read miss: update the valid bits as the exit requires, then
 * the line locks. A line left with no valid sectors (core read error, failed or
 * skipped backfill, a restart) is unmapped by its last holder: eviction counts
 * every mapped line as cached. That decision and the unlock of lines nobody
 * waits for happen under the hash bucket write lock, so no one can look a line
 * up and join it in between. A line with waiters only changes hands (no one
 * joins past a waiter, so the waiter at the head is granted when the holders
 * are gone), so it is unlocked after the bucket lock is dropped: granting a
 * waiter may run its handler synchronously.
 */
void ocf_engine_shared_miss_release(struct ocf_request *req,
		enum ocf_shared_miss_exit exit)
{
	struct ocf_cache *cache = req->cache;
	struct ocf_alock *c = ocf_cache_line_concurrency(cache);
	ocf_cache_line_t line;
	uint32_t i;

	ENV_BUG_ON(!req->shared_miss || req->alock_rw != OCF_READ);

	ocf_hb_req_prot_lock_wr(req);

	if (exit == OCF_SHARED_MISS_BACKFILLED) {
		if (env_atomic_read(&cache->backfill_err_gen) ==
				req->backfill_err_gen) {
			ocf_engine_shared_miss_set_valid(req);
		} else {
			env_atomic64_inc(&cache->shared_read_miss.gen_skipped);
			ocf_engine_shared_miss_purge(req);
		}
	} else if (exit == OCF_SHARED_MISS_FAILED) {
		ocf_engine_shared_miss_purge(req);
	}

	for (i = 0; i < req->core_line_count; i++) {
		if (req->map[i].status == LOOKUP_MISS)
			continue;
		if (!ocf_alock_is_index_locked(c, req, i))
			continue;

		line = req->map[i].coll_idx;

		if (ocf_cache_line_are_waiters(c, line))
			continue;

		if (!metadata_test_valid_any(cache, line) &&
				ocf_alock_is_sole_rd_miss(c, line)) {
			ocf_metadata_start_collision_shared_access(cache, line);
			set_cache_line_invalid_no_flush(cache, 0,
					ocf_line_end_block(cache), line);
			ocf_metadata_end_collision_shared_access(cache, line);
			env_atomic64_inc(&cache->shared_read_miss.unmapped);
		}

		ocf_alock_unlock_one_rd(c, line);
		ocf_alock_mark_index_locked(c, req, i, false);
	}

	ocf_hb_req_prot_unlock_wr(req);

	/* lines with waiters */
	ocf_req_unlock_rd(c, req);
}

static int _ocf_engine_shared_miss_invalidate_do(struct ocf_request *req)
{
	ocf_engine_shared_miss_release(req, OCF_SHARED_MISS_FAILED);

	ocf_req_put(req);

	return 0;
}

static int _ocf_engine_shared_miss_abort_do(struct ocf_request *req)
{
	ocf_engine_shared_miss_release(req, OCF_SHARED_MISS_RESTART);

	ocf_req_put(req);

	return 0;
}

/*
 * Error path of a shared read miss, in place of ocf_engine_invalidate(), when
 * a cache write may have been issued (backfill error) or the core read failed:
 * purge the range.
 */
void ocf_engine_shared_miss_invalidate(struct ocf_request *req)
{
	ocf_queue_push_req_cb(req, _ocf_engine_shared_miss_invalidate_do,
			OCF_QUEUE_ALLOW_SYNC | OCF_QUEUE_PRIO_HIGH);
}

/*
 * Error path of a shared read miss when nothing reached the cache (no
 * backfill buffer): valid bits stay as they are; a purge would only drop
 * sectors other holders backfilled.
 */
void ocf_engine_shared_miss_abort(struct ocf_request *req)
{
	ocf_queue_push_req_cb(req, _ocf_engine_shared_miss_abort_do,
			OCF_QUEUE_ALLOW_SYNC | OCF_QUEUE_PRIO_HIGH);
}

static int lock_clines(struct ocf_request *req)
{
	struct ocf_alock *c = ocf_cache_line_concurrency(req->cache);
	int lock_type = OCF_WRITE;

	if (req->rw == OCF_READ && ocf_engine_is_hit(req)) {
		lock_type = OCF_READ;
	} else if (ocf_engine_shared_read_miss(req)) {
		int lock;

		/* Set before the lock: a grant may resume the request on
		 * another thread before this returns
		 */
		req->shared_miss = true;
		ocf_engine_downgrade_remapped(req);
		lock = ocf_req_async_lock_rd_miss(c, req,
				req->engine_cbs->resume);
		if (lock < 0)
			ocf_engine_shared_miss_lock_error(req);
		else
			env_atomic64_inc(&req->cache->shared_read_miss.locked);
		return lock;
	}

	return lock_type == OCF_WRITE ?
		ocf_req_async_lock_wr(c, req, req->engine_cbs->resume) :
		ocf_req_async_lock_rd(c, req, req->engine_cbs->resume);
}

/* Attempt to map cachelines marked as LOOKUP_MISS.
 * Caller must assure that request map info is up to date (request
 * is traversed).
 */
static inline void ocf_prepare_clines_miss(struct ocf_request *req)
{
	bool part_has_space;

	part_has_space = ocf_user_part_has_space(req);
	if (!part_has_space) {
		/* adding more cachelines to target partition would overflow
		   it - requesting eviction from target partition only */
		ocf_req_set_part_evict(req);
	} else {
		/* evict from any partition */
		ocf_req_clear_part_evict(req);
	}

	ocf_engine_remap(req);

	if (!ocf_req_test_mapping_error(req))
		ocf_promotion_req_purge(req->cache->promotion_policy, req);
}

int ocf_engine_prepare_clines(struct ocf_request *req)
{
	struct ocf_cache *cache = req->cache;
	struct ocf_user_part *user_part = &cache->user_parts[req->part_id];
	bool mapped;
	bool promote = true;
	int lock = -OCF_ERR_NO_LOCK;
	ocf_part_id_t part_id;

	/* requests to disabled partitions go in pass-through */
	if (!ocf_user_part_is_enabled(user_part)) {
		ocf_req_set_mapping_error(req);
		return -OCF_ERR_NO_LOCK;
	}

	/* Calculate hashes for hash-bucket locking */
	ocf_req_hash(req);

	/* Read-lock hash buckets associated with request target core & LBAs
	 * (core lines) to assure that cache mapping for these core lines does
	 * not change during traversation */
	ocf_hb_req_prot_lock_rd(req);

	/* check CL status */
	ocf_engine_lookup(req);

	mapped = ocf_engine_is_mapped(req);
	if (mapped) {
		lock = lock_clines(req);
		if (lock < 0)
			ocf_req_set_mapping_error(req);
		else
			ocf_engine_set_hot(req);
		ocf_hb_req_prot_unlock_rd(req);
		return lock;
	}

	/* check if request should promote cachelines */
	promote = ocf_promotion_req_should_promote(
			cache->promotion_policy, req);
	if (!promote) {
		ocf_req_set_mapping_error(req);
		ocf_hb_req_prot_unlock_rd(req);
		return lock;
	}

	/* Mapping must be performed holding (at least) hash-bucket write lock */
	ocf_hb_req_prot_lock_upgrade(req);

	/* Repeat lookup after upgrading lock */
	ocf_engine_lookup(req);

	if (unlikely(ocf_engine_is_mapped(req))) {
		lock = lock_clines(req);
		ocf_engine_set_hot(req);
		ocf_hb_req_prot_unlock_wr(req);
		return lock;
	}

	ocf_prepare_clines_miss(req);
	if (!ocf_req_test_mapping_error(req)) {
		lock = lock_clines(req);
		if (lock < 0) {
			/* Mapping succeeded, but we failed to acquire cacheline lock.
			 * Don't try to evict, just return error to caller */
			ocf_req_set_mapping_error(req);
		}
	}

	if (!ocf_req_test_mapping_error(req))
		ocf_engine_set_hot(req);

	ocf_hb_req_prot_unlock_wr(req);

	if (ocf_req_is_cleaning_required(req)) {
		for_each_user_part(cache, user_part, part_id) {
			if (!ocf_user_part_is_valid(user_part))
				continue;
			ocf_lru_clean(cache, user_part, req->io_queue, 128);
		}
	}

	return lock;
}

static int _ocf_engine_clean_getter(struct ocf_cache *cache,
		void *getter_context, uint32_t item, ocf_cache_line_t *line)
{
	struct ocf_request *req = getter_context;
	struct ocf_map_info *entry;

	if (unlikely(item >= req->core_line_count))
		return -1;

	entry = &req->map[item];

	if (entry->status != LOOKUP_HIT && entry->status != LOOKUP_HIT_INVALID)
		return -1;

	if (!metadata_test_dirty(cache, entry->coll_idx))
		return -1;

	/* Line to be cleaned found, go to next item and return */
	*line = entry->coll_idx;
	return 0;
}

void ocf_engine_clean(struct ocf_request *req)
{
	/* Initialize attributes for cleaner */
	struct ocf_cleaner_attribs attribs = {
			.lock_cacheline = false,

			.cmpl_context = req,
			.cmpl_fn = _ocf_engine_clean_end,

			.getter = _ocf_engine_clean_getter,
			.getter_context = req,

			.count = req->core_line_count,
			.io_queue = req->io_queue
	};

	/* Start cleaning */
	ocf_cleaner_fire(req->cache, &attribs);
}

void ocf_engine_update_block_stats(struct ocf_request *req)
{
	ocf_core_stats_vol_block_update(req->core, req->part_id, req->rw,
			req->bytes);
}

void ocf_engine_update_request_stats(struct ocf_request *req)
{
	ocf_core_stats_request_update(req->core, req->part_id, req->rw,
			req->info.hit_no, req->core_line_count,
			req->is_deferred);
}

void inc_fallback_pt_error_counter(ocf_cache_t cache)
{
	ENV_BUG_ON(env_atomic_read(&cache->fallback_pt_error_counter) < 0);

	if (cache->fallback_pt_error_threshold == OCF_CACHE_FALLBACK_PT_INACTIVE)
		return;

	if (env_atomic_inc_return(&cache->fallback_pt_error_counter) ==
			cache->fallback_pt_error_threshold) {
		ocf_cache_log(cache, log_info, "Error threshold reached. "
				"Fallback Pass Through activated\n");
	}
}

static int _ocf_engine_refresh(struct ocf_request *req)
{
	int result;

	/* Check under metadata RD lock */
	ocf_hb_req_prot_lock_rd(req);

	result = ocf_engine_check(req);

	ocf_hb_req_prot_unlock_rd(req);

	if (result == 0) {

		/* Refresh successful, can process with original IO interface */
		req->engine_handler = req->priv;
		req->priv = NULL;

		req->engine_handler(req);
	} else {
		ENV_WARN(true, "Inconsistent request");
		req->error = -OCF_ERR_INVAL;

		/* Complete request */
		req->complete(req, req->error);

		/* Release WRITE lock of request */
		ocf_req_unlock(ocf_cache_line_concurrency(req->cache), req);

		/* Release OCF request */
		ocf_req_put(req);
	}

	return 0;
}

void ocf_engine_on_resume(struct ocf_request *req)
{
	ENV_BUG_ON(req->priv);
	OCF_CHECK_NULL(req->engine_handler);

	/* Exchange engine handler */
	req->priv = (void *)req->engine_handler;

	OCF_DEBUG_RQ(req, "On resume");

	ocf_queue_push_req_cb(req, _ocf_engine_refresh, OCF_QUEUE_PRIO_HIGH);
}
