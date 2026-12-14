/*
 * Copyright(c) 2026 Unvertical
 * SPDX-License-Identifier: BSD-3-Clause
 */

/*
 * lock_clines(): the shared read-miss lock path and its error handling. A
 * failed shared-miss lock must unmap and release the lines this request
 * mapped (LOOKUP_REMAPPED), leave all other lines alone, drop shared_miss and
 * not count a lock; the error code is passed through.
 *
 * <tested_file_path>src/engine/engine_common.c</tested_file_path>
 * <tested_function>lock_clines</tested_function>
 * <functions_to_leave>
 *   ocf_engine_shared_read_miss
 *   ocf_engine_downgrade_remapped
 *   ocf_engine_shared_miss_lock_error
 *   ocf_engine_is_hit
 *   ocf_engine_needs_repart
 * </functions_to_leave>
 */

#undef static

#undef inline


#include <stdarg.h>
#include <stddef.h>
#include <setjmp.h>
#include <cmocka.h>
#include "print_desc.h"

#include "ocf/ocf.h"
#include "../ocf_priv.h"
#include "../ocf_cache_priv.h"
#include "../ocf_queue_priv.h"
#include "engine_common.h"
#include "engine_debug.h"
#include "../utils/utils_cache_line.h"
#include "../ocf_request.h"
#include "../utils/utils_cleaner.h"
#include "../utils/utils_user_part.h"
#include "../metadata/metadata.h"
#include "../ocf_space.h"
#include "../promotion/promotion.h"
#include "../concurrency/ocf_concurrency.h"

#include "engine/engine_common.c/lock_clines_generated_wraps.c"

#define LINES 4
#define LINE_BASE 100	/* coll_idx of entry i is LINE_BASE + i */
#define END_BLOCK 63

static int downgraded[LINES];
static int unlocked[LINES];
static int unmapped[LINES];
static int lock_rd_miss_calls, lock_wr_calls, lock_rd_calls;
static int lock_ret;
static bool atomic_volume;

static struct ocf_alock *alock_dummy = (struct ocf_alock *)0x1;

uint64_t __wrap_ocf_line_end_block(struct ocf_cache *cache)
{
	return END_BLOCK;
}

struct ocf_alock *__wrap_ocf_cache_line_concurrency(ocf_cache_t cache)
{
	return alock_dummy;
}

int __wrap_ocf_volume_is_atomic(ocf_volume_t volume)
{
	return atomic_volume;
}

void __wrap_ocf_alock_downgrade_one_wr_to_rd_miss(struct ocf_alock *alock,
		ocf_cache_line_t line)
{
	downgraded[line - LINE_BASE]++;
}

void __wrap_ocf_alock_unlock_one_rd(struct ocf_alock *alock,
		ocf_cache_line_t line)
{
	unlocked[line - LINE_BASE]++;
}

bool __wrap_ocf_alock_is_index_locked(struct ocf_alock *alock,
		struct ocf_request *req, unsigned index)
{
	return req->alock_status[0] & (1u << index);
}

void __wrap_ocf_alock_mark_index_locked(struct ocf_alock *alock,
		struct ocf_request *req, unsigned index, bool locked)
{
	if (locked)
		req->alock_status[0] |= 1u << index;
	else
		req->alock_status[0] &= ~(1u << index);
}

void __wrap_set_cache_line_invalid_no_flush(struct ocf_cache *cache,
		uint8_t start_bit, uint8_t end_bit, ocf_cache_line_t line)
{
	assert_int_equal(start_bit, 0);
	assert_int_equal(end_bit, END_BLOCK);
	unmapped[line - LINE_BASE]++;
}

void __wrap_ocf_metadata_start_collision_shared_access(
		struct ocf_cache *cache, ocf_cache_line_t line)
{
}

void __wrap_ocf_metadata_end_collision_shared_access(
		struct ocf_cache *cache, ocf_cache_line_t line)
{
}

int __wrap_ocf_req_async_lock_rd_miss(struct ocf_alock *c,
		struct ocf_request *req, ocf_req_async_lock_cb cmpl)
{
	lock_rd_miss_calls++;
	return lock_ret;
}

int __wrap_ocf_req_async_lock_wr(struct ocf_alock *c,
		struct ocf_request *req, ocf_req_async_lock_cb cmpl)
{
	lock_wr_calls++;
	return lock_ret;
}

int __wrap_ocf_req_async_lock_rd(struct ocf_alock *c,
		struct ocf_request *req, ocf_req_async_lock_cb cmpl)
{
	lock_rd_calls++;
	return lock_ret;
}

static struct ocf_cache cache;
static struct ocf_cache_device device;
static struct ocf_engine_callbacks cbs;
static uint8_t alock_status[8];
static struct ocf_request *req;

static int setup(void **state)
{
	req = calloc(1, sizeof(*req) + LINES * sizeof(struct ocf_map_info));
	if (!req)
		return -1;
	return 0;
}

static int teardown(void **state)
{
	free(req);
	return 0;
}

/* Read miss of LINES lines with the given statuses; shared lock switch on.
 * Entries with status REMAPPED are write locked by eviction: index bit set
 * when locked[i]. */
static void prepare(const uint8_t *status, const bool *locked, bool sw)
{
	uint32_t i;

	memset(&cache, 0, sizeof(cache));
	memset(req, 0, sizeof(*req) + LINES * sizeof(struct ocf_map_info));
	memset(alock_status, 0, sizeof(alock_status));
	memset(downgraded, 0, sizeof(downgraded));
	memset(unlocked, 0, sizeof(unlocked));
	memset(unmapped, 0, sizeof(unmapped));
	lock_rd_miss_calls = lock_wr_calls = lock_rd_calls = 0;
	atomic_volume = false;

	cache.device = &device;
	env_atomic_set(&cache.shared_read_miss_lock, sw);

	req->cache = &cache;
	req->engine_cbs = &cbs;
	req->rw = OCF_READ;
	req->map = req->__map;
	req->core_line_count = LINES;
	req->alock_status = alock_status;
	req->info.hit_no = 2;	/* partial: not a hit */

	for (i = 0; i < LINES; i++) {
		req->map[i].status = status[i];
		req->map[i].coll_idx = LINE_BASE + i;
		if (locked[i])
			alock_status[0] |= 1u << i;
	}
}

static const uint8_t mixed[LINES] = {LOOKUP_HIT, LOOKUP_REMAPPED,
		LOOKUP_HIT_INVALID, LOOKUP_REMAPPED};

static void lock_clines_test01(void **state)
{
	const bool locked[LINES] = {true, true, true, true};
	int ret;

	print_test_description("Shared-miss lock fails: remapped lines are "
			"unmapped and released, others untouched\n");

	prepare(mixed, locked, true);
	lock_ret = -OCF_ERR_NO_MEM;

	ret = lock_clines(req);

	assert_int_equal(ret, -OCF_ERR_NO_MEM);
	assert_int_equal(lock_rd_miss_calls, 1);
	assert_int_equal(lock_wr_calls, 0);

	assert_int_equal(req->map[0].status, LOOKUP_HIT);
	assert_int_equal(req->map[1].status, LOOKUP_MISS);
	assert_int_equal(req->map[2].status, LOOKUP_HIT_INVALID);
	assert_int_equal(req->map[3].status, LOOKUP_MISS);

	/* downgraded before the lock call, only remapped ones */
	assert_int_equal(downgraded[0], 0);
	assert_int_equal(downgraded[1], 1);
	assert_int_equal(downgraded[2], 0);
	assert_int_equal(downgraded[3], 1);

	assert_int_equal(unmapped[0], 0);
	assert_int_equal(unmapped[1], 1);
	assert_int_equal(unmapped[2], 0);
	assert_int_equal(unmapped[3], 1);

	assert_int_equal(unlocked[0], 0);
	assert_int_equal(unlocked[1], 1);
	assert_int_equal(unlocked[2], 0);
	assert_int_equal(unlocked[3], 1);

	/* bits of the remapped entries cleared, the others kept */
	assert_int_equal(alock_status[0], 0x5);

	assert_false(req->shared_miss);
	assert_int_equal(env_atomic64_read(&cache.shared_read_miss.locked), 0);
}

static void lock_clines_test02(void **state)
{
	/* the second remapped entry's lock was never recorded */
	const bool locked[LINES] = {false, true, false, false};
	int ret;

	print_test_description("Shared-miss lock fails, a remapped line without "
			"index bit: unmapped, not unlocked\n");

	prepare(mixed, locked, true);
	lock_ret = -OCF_ERR_NO_MEM;

	ret = lock_clines(req);

	assert_int_equal(ret, -OCF_ERR_NO_MEM);
	assert_int_equal(req->map[1].status, LOOKUP_MISS);
	assert_int_equal(req->map[3].status, LOOKUP_MISS);
	assert_int_equal(unmapped[1], 1);
	assert_int_equal(unmapped[3], 1);
	assert_int_equal(unlocked[1], 1);
	assert_int_equal(unlocked[3], 0);
	assert_int_equal(alock_status[0], 0);
	assert_false(req->shared_miss);
	assert_int_equal(env_atomic64_read(&cache.shared_read_miss.locked), 0);
}

static void lock_clines_success(int lock)
{
	const bool locked[LINES] = {false, true, false, true};
	uint32_t i;
	int ret;

	prepare(mixed, locked, true);
	lock_ret = lock;

	ret = lock_clines(req);

	assert_int_equal(ret, lock);
	assert_int_equal(lock_rd_miss_calls, 1);
	assert_int_equal(lock_wr_calls, 0);
	assert_true(req->shared_miss);
	assert_int_equal(env_atomic64_read(&cache.shared_read_miss.locked), 1);
	assert_int_equal(req->map[1].status, LOOKUP_REMAPPED);
	assert_int_equal(req->map[3].status, LOOKUP_REMAPPED);
	assert_int_equal(alock_status[0], 0xa);
	for (i = 0; i < LINES; i++) {
		assert_int_equal(unmapped[i], 0);
		assert_int_equal(unlocked[i], 0);
	}
}

static void lock_clines_test03(void **state)
{
	print_test_description("Shared-miss lock acquired: shared_miss set, "
			"counted, nothing unmapped\n");
	lock_clines_success(OCF_LOCK_ACQUIRED);
}

static void lock_clines_test04(void **state)
{
	print_test_description("Shared-miss lock queued: shared_miss set, "
			"counted, nothing unmapped\n");
	lock_clines_success(OCF_LOCK_NOT_ACQUIRED);
}

static void lock_clines_test05(void **state)
{
	const bool locked[LINES] = {false, true, false, true};
	uint32_t i;
	int ret;

	print_test_description("Switch off: exclusive lock, no shared-miss "
			"handling\n");

	prepare(mixed, locked, false);
	lock_ret = -OCF_ERR_NO_MEM;

	ret = lock_clines(req);

	assert_int_equal(ret, -OCF_ERR_NO_MEM);
	assert_int_equal(lock_wr_calls, 1);
	assert_int_equal(lock_rd_miss_calls, 0);
	assert_false(req->shared_miss);
	assert_int_equal(env_atomic64_read(&cache.shared_read_miss.locked), 0);
	assert_int_equal(req->map[1].status, LOOKUP_REMAPPED);
	assert_int_equal(req->map[3].status, LOOKUP_REMAPPED);
	assert_int_equal(alock_status[0], 0xa);
	for (i = 0; i < LINES; i++) {
		assert_int_equal(downgraded[i], 0);
		assert_int_equal(unmapped[i], 0);
		assert_int_equal(unlocked[i], 0);
	}
}

static void lock_clines_test06(void **state)
{
	const bool locked[LINES] = {false, true, false, true};
	uint32_t i;
	int ret;

	print_test_description("Switch on, atomic cache volume: exclusive "
			"lock, no shared-miss handling\n");

	prepare(mixed, locked, true);
	atomic_volume = true;
	lock_ret = OCF_LOCK_ACQUIRED;

	ret = lock_clines(req);

	assert_int_equal(ret, OCF_LOCK_ACQUIRED);
	assert_int_equal(lock_wr_calls, 1);
	assert_int_equal(lock_rd_miss_calls, 0);
	assert_false(req->shared_miss);
	assert_int_equal(env_atomic64_read(&cache.shared_read_miss.locked), 0);
	for (i = 0; i < LINES; i++) {
		assert_int_equal(downgraded[i], 0);
		assert_int_equal(unmapped[i], 0);
		assert_int_equal(unlocked[i], 0);
	}
}

int main(void)
{
	const struct CMUnitTest tests[] = {
		cmocka_unit_test_setup_teardown(lock_clines_test01, setup, teardown),
		cmocka_unit_test_setup_teardown(lock_clines_test02, setup, teardown),
		cmocka_unit_test_setup_teardown(lock_clines_test03, setup, teardown),
		cmocka_unit_test_setup_teardown(lock_clines_test04, setup, teardown),
		cmocka_unit_test_setup_teardown(lock_clines_test05, setup, teardown),
		cmocka_unit_test_setup_teardown(lock_clines_test06, setup, teardown),
	};

	print_message("Unit test for lock_clines\n");

	return cmocka_run_group_tests(tests, NULL, NULL);
}
