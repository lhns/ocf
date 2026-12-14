/*
 * Copyright(c) 2026 Unvertical
 * SPDX-License-Identifier: BSD-3-Clause
 */

/*
 * Cache line lock modes (OCF_READ, OCF_ALOCK_RD_MISS, OCF_WRITE) of
 * utils_alock.c: state machine of the lock byte, FIFO grants, and a random
 * multi-thread test that checks which holders may share a line.
 *
 * <tested_file_path>src/concurrency/ocf_cache_line_concurrency.c</tested_file_path>
 * <tested_function>ocf_req_async_lock_rd_miss</tested_function>
 * <functions_to_leave>
 *   ocf_cache_line_concurrency_init
 *   ocf_cache_line_concurrency_deinit
 *   ocf_req_async_lock_rd
 *   ocf_req_async_lock_rd_miss
 *   ocf_req_async_lock_wr
 *   ocf_req_unlock_wr
 *   ocf_req_unlock_rd
 *   ocf_req_unlock
 *   ocf_cache_line_unlock_rd
 *   ocf_cache_line_unlock_wr
 *   ocf_cache_line_try_lock_rd
 *   ocf_cache_line_try_lock_wr
 *   ocf_cache_line_is_used
 *   __are_waiters
 *   __add_waiter
 *   __try_lock_wr
 *   __try_lock_rd_idle
 *   __try_lock_rd
 *   __unlock_wr
 *   __unlock_rd
 *   __try_lock_wr2wr
 *   __try_lock_wr2rd
 *   __try_lock_rd2wr
 *   __try_lock_rd2rd
 *  __lock_cache_line_wr
 *  __lock_cache_line_rd
 *  __unlock_cache_line_rd_common
 *  __unlock_cache_line_rd
 *  __unlock_cache_line_wr_common
 *  __unlock_cache_line_wr
 *  __remove_line_from_waiters_list
 *  _ocf_req_needs_cl_lock
 *  _ocf_req_trylock_rd
 *  _ocf_req_lock_rd
 *  _ocf_req_lock_wr
 *  _ocf_req_trylock_wr
 *  _req_on_lock
 *  ocf_cache_line_are_waiters
 *  ocf_cl_lock_line_needs_lock
 *  ocf_cl_lock_line_get_entry
 *  ocf_cl_lock_line_is_acting
 *  ocf_cl_lock_line_slow
 *  ocf_cl_lock_get_entries_count
 *  ocf_cl_lock_line_fast
 * </functions_to_leave>
 */

#undef static

#undef inline

#define TEST_MAX_MAP_SIZE 32

#include <stdarg.h>
#include <stddef.h>
#include <setjmp.h>
#include <cmocka.h>
#include <unistd.h>
#include <time.h>
#include "print_desc.h"

#include "ocf_concurrency.h"
#include "../ocf_priv.h"
#include "../ocf_request.h"
#include "../utils/utils_cache_line.h"
#include "../utils/utils_realloc.h"

#include "concurrency/ocf_cache_line_concurrency.c/ocf_alock_modes_generated_wraps.c"

#include "../utils/utils_alock.c"

#define LOCK_WAIT_TIMEOUT 5

int __wrap_ocf_alock_init(struct ocf_alock **self, unsigned num_entries,
  const char* name, struct ocf_alock_lock_cbs *cbs, ocf_cache_t cache)
{
	return ocf_alock_init(self, num_entries, name, cbs, cache);
}

void __wrap_ocf_alock_waitlist_remove_entry(struct ocf_alock *alock,
 struct ocf_request *req, ocf_cache_line_t entry, int i, int rw)
{
	ocf_alock_waitlist_remove_entry(alock, req, entry, i, rw);
}

void __wrap_ocf_alock_deinit(struct ocf_alock **self)
{
	ocf_alock_deinit(self);
}

void __wrap_ocf_alock_mark_index_locked(struct ocf_alock *alock,
  struct ocf_request *req, unsigned index, _Bool locked)
{
	ocf_alock_mark_index_locked(alock, req, index, locked);
}

void __wrap_ocf_alock_unlock_one_wr(struct ocf_alock *alock,
  const ocf_cache_line_t entry_idx)
{
	ocf_alock_unlock_one_wr(alock, entry_idx);
}

int __wrap_ocf_alock_lock_wr(struct ocf_alock *alock,
  struct ocf_request *req, ocf_req_async_lock_cb cmpl)
{
	return ocf_alock_lock_wr(alock, req, cmpl);
}

int __wrap_ocf_alock_lock_rd(struct ocf_alock *alock,
  struct ocf_request *req, ocf_req_async_lock_cb cmpl)
{
	return ocf_alock_lock_rd(alock, req, cmpl);
}


void __wrap_ocf_alock_unlock_one_rd(struct ocf_alock *alock,
  const ocf_cache_line_t entry)
{
	ocf_alock_unlock_one_rd(alock, entry);
}

void __wrap_ocf_alock_is_index_locked(struct ocf_alock *alock,
		  struct ocf_request *req, unsigned index)
{
	ocf_alock_is_index_locked(alock, req, index);
}

bool __wrap_ocf_alock_lock_one_wr(struct ocf_alock *alock,
		  const ocf_cache_line_t entry, ocf_req_async_lock_cb cmpl,
		  void *req, uint32_t idx)
{
	usleep(rand() % 100);
	return ocf_alock_lock_one_wr(alock, entry, cmpl, req, idx);
}

bool __wrap_ocf_alock_trylock_entry_rd_idle(struct ocf_alock *alock,
		  ocf_cache_line_t entry)
{
	return ocf_alock_trylock_entry_rd_idle(alock, entry);
}

bool __wrap_ocf_alock_lock_one_rd(struct ocf_alock *alock, const ocf_cache_line_t entry, int mode,
       ocf_req_async_lock_cb cmpl, void *req, uint32_t idx)
{
	usleep(rand() % 100);
	return ocf_alock_lock_one_rd(alock, entry, mode, cmpl, req, idx);
}

bool __wrap_ocf_alock_trylock_entry_rd_miss_idle(struct ocf_alock *alock,
		  ocf_cache_line_t entry)
{
	return ocf_alock_trylock_entry_rd_miss_idle(alock, entry);
}

int __wrap_ocf_alock_lock_rd_miss(struct ocf_alock *alock,
  struct ocf_request *req, ocf_req_async_lock_cb cmpl)
{
	return ocf_alock_lock_rd_miss(alock, req, cmpl);
}

bool __wrap_ocf_alock_waitlist_is_empty(struct ocf_alock *alock, ocf_cache_line_t entry)
{
	return ocf_alock_waitlist_is_empty(alock, entry);
}

bool __wrap_ocf_alock_trylock_one_rd(struct ocf_alock *alock, ocf_cache_line_t entry)
{
	return ocf_alock_trylock_one_rd(alock, entry);
}

bool __wrap_ocf_alock_trylock_entry_wr(struct ocf_alock *alock, ocf_cache_line_t entry)
{
	return ocf_alock_trylock_entry_wr(alock, entry);
}

void __wrap___assert_fail (const char *__assertion, const char *__file,
      unsigned int __line, const char *__function)
{
	print_message("assertion failure %s in %s:%u %s\n",
		__assertion, __file, __line, __function);
}

int __wrap_list_empty(struct list_head *l1)
{
	return l1->next == l1;
}

void __wrap_list_del(struct list_head *it)
{
	it->next->prev = it->prev;
	it->prev->next = it->next;
}

void __wrap_list_add_tail(struct list_head *it, struct list_head *l1)
{
	it->prev = l1->prev;
	it->next = l1;

	l1->prev->next = it;
	l1->prev = it;
}

void __wrap_ocf_realloc_cp(void** mem, size_t size, size_t count, size_t *limit)
{
	if (*mem)
		free(*mem);

	if (count == 0)
		return;

	*mem = malloc(size * count);
	memset(*mem, 0, size * count);

	*limit = count;
}

const char *__wrap_ocf_cache_get_name(ocf_cache_t cache)
{
	return "test";
}

int __wrap_snprintf (char *__restrict __s, size_t __maxlen,
	const char *__restrict __format, ...)
{
	va_list args;
	int ret;

	va_start(args, __format);
	ret = vsnprintf(__s, __maxlen, __format, args);
	va_end(args);

	return ret;
}

ocf_ctx_t ocf_cache_get_ctx(ocf_cache_t cache)
{
	return NULL;
}

int __wrap_ocf_log_raw(ocf_logger_t logger, ocf_logger_lvl_t lvl, const char *fmt, ...)
{
	char buf[1024];

	va_list args;
	int ret;

	va_start(args, fmt);
	vsnprintf(buf, sizeof(buf), fmt, args);
	va_end(args);

	printf(buf);

	return 0;
}


/* ------------------------------------------------------------------------
 * Deterministic state machine tests
 *
 * Lock byte: 0 idle, 0x01-0x7f plain readers, 0x81-0xfe shared-miss holders,
 * 0xff writer.
 * ---------------------------------------------------------------------- */

#define BYTE_IDLE	0x00
#define BYTE_RD(n)	((uint8_t)(n))
#define BYTE_MISS(n)	((uint8_t)(0x80 | (n)))
#define BYTE_WR		0xff

#define RD_CAP		127
#define MISS_CAP	126

#define DET_LINES	16

/* a single-line request and what happened to it */
struct dreq {
	struct ocf_request r;
	struct ocf_map_info map[1];
	uint8_t st[8];
	int mode;
	int grant;	/* order of the grant, 0 while waiting */
	int line;
	bool released;
};

static int grant_seq;

static void det_cb(struct ocf_request *req)
{
	((struct dreq *)req)->grant = ++grant_seq;
}

static uint8_t lbyte(struct ocf_alock *c, unsigned line)
{
	return env_atomic8_read(&c->access[line]);
}

/* No entry has waiters but is idle: an idle entry could be taken by a fast
 * path ahead of them */
static void check_waiters_imply_held(struct ocf_alock *c)
{
	unsigned i;

	for (i = 0; i < DET_LINES; i++) {
		if (!ocf_alock_waitlist_is_empty(c, i))
			assert_int_not_equal(lbyte(c, i), BYTE_IDLE);
	}
}

static void dlock(struct ocf_alock *c, struct dreq *d, int mode, int line)
{
	int ret;

	memset(d, 0, sizeof(*d));
	d->r.map = d->map;
	d->r.alock_status = d->st;
	d->r.core_line_count = 1;
	d->map[0].status = LOOKUP_HIT;
	d->map[0].coll_idx = line;
	d->mode = mode;
	d->line = line;

	if (mode == OCF_WRITE)
		ret = ocf_req_async_lock_wr(c, &d->r, det_cb);
	else if (mode == OCF_READ)
		ret = ocf_req_async_lock_rd(c, &d->r, det_cb);
	else
		ret = ocf_req_async_lock_rd_miss(c, &d->r, det_cb);

	assert_true(ret == OCF_LOCK_ACQUIRED || ret == OCF_LOCK_NOT_ACQUIRED);
	/* an immediate acquire does not call back */
	if (ret == OCF_LOCK_ACQUIRED)
		d->grant = ++grant_seq;

	check_waiters_imply_held(c);
}

static void dunlock(struct ocf_alock *c, struct dreq *d)
{
	assert_true(d->grant != 0 && !d->released);
	d->released = true;
	ocf_req_unlock(c, &d->r);
	check_waiters_imply_held(c);
}

static bool granted(struct dreq *d)
{
	return d->grant != 0;
}

static struct ocf_alock *det_init(void)
{
	struct ocf_alock *c = NULL;

	grant_seq = 0;
	assert_int_equal(0, ocf_cache_line_concurrency_init(&c, DET_LINES, NULL));

	return c;
}

static void det_fini(struct ocf_alock *c)
{
	unsigned i;

	for (i = 0; i < DET_LINES; i++)
		assert_int_equal(lbyte(c, i), BYTE_IDLE);
	assert_int_equal(ocf_alock_waitlist_count(c), 0);
	for (i = 0; i < DET_LINES; i++)
		assert_true(ocf_alock_waitlist_is_empty(c, i));

	ocf_cache_line_concurrency_deinit(&c);
}

static void alock_idle_to_held_and_back(void **state)
{
	struct ocf_alock *c = det_init();
	struct dreq a, b, w;

	print_test_description("Each class counts up from idle and back to idle");

	dlock(c, &a, OCF_READ, 1);
	assert_int_equal(lbyte(c, 1), BYTE_RD(1));
	dlock(c, &b, OCF_READ, 1);
	assert_true(granted(&b));
	assert_int_equal(lbyte(c, 1), BYTE_RD(2));
	dunlock(c, &a);
	assert_int_equal(lbyte(c, 1), BYTE_RD(1));
	dunlock(c, &b);
	assert_int_equal(lbyte(c, 1), BYTE_IDLE);

	dlock(c, &a, OCF_ALOCK_RD_MISS, 2);
	assert_int_equal(lbyte(c, 2), BYTE_MISS(1));
	dlock(c, &b, OCF_ALOCK_RD_MISS, 2);
	assert_true(granted(&b));
	assert_int_equal(lbyte(c, 2), BYTE_MISS(2));
	dunlock(c, &b);
	assert_int_equal(lbyte(c, 2), BYTE_MISS(1));
	dunlock(c, &a);
	assert_int_equal(lbyte(c, 2), BYTE_IDLE);

	dlock(c, &w, OCF_WRITE, 3);
	assert_int_equal(lbyte(c, 3), BYTE_WR);
	dunlock(c, &w);
	assert_int_equal(lbyte(c, 3), BYTE_IDLE);

	det_fini(c);
}

static void alock_fast_trylocks(void **state)
{
	struct ocf_alock *c = det_init();

	print_test_description("Fast-path trylocks take an idle entry only, in their class");

	assert_true(ocf_alock_trylock_one_rd(c, 0));
	assert_int_equal(lbyte(c, 0), BYTE_RD(1));
	assert_false(ocf_alock_trylock_one_rd(c, 0));
	assert_false(ocf_alock_trylock_entry_rd_miss_idle(c, 0));
	assert_false(ocf_alock_trylock_entry_wr(c, 0));
	ocf_alock_unlock_one_rd(c, 0);
	assert_int_equal(lbyte(c, 0), BYTE_IDLE);

	assert_true(ocf_alock_trylock_entry_rd_miss_idle(c, 0));
	assert_int_equal(lbyte(c, 0), BYTE_MISS(1));
	assert_false(ocf_alock_trylock_one_rd(c, 0));
	assert_false(ocf_alock_trylock_entry_rd_miss_idle(c, 0));
	assert_false(ocf_alock_trylock_entry_wr(c, 0));
	ocf_alock_unlock_one_rd(c, 0);
	assert_int_equal(lbyte(c, 0), BYTE_IDLE);

	assert_true(ocf_alock_trylock_entry_wr(c, 0));
	assert_int_equal(lbyte(c, 0), BYTE_WR);
	assert_false(ocf_alock_trylock_one_rd(c, 0));
	assert_false(ocf_alock_trylock_entry_rd_miss_idle(c, 0));
	assert_false(ocf_alock_trylock_entry_wr(c, 0));
	ocf_alock_unlock_one_wr(c, 0);
	assert_int_equal(lbyte(c, 0), BYTE_IDLE);

	det_fini(c);
}

static void alock_compat_matrix(void **state)
{
	static const int modes[] = { OCF_READ, OCF_ALOCK_RD_MISS, OCF_WRITE };
	static const uint8_t first[] = { BYTE_RD(1), BYTE_MISS(1), BYTE_WR };
	struct ocf_alock *c = det_init();
	struct dreq h, x;
	int hi, xi;

	print_test_description("Holder x requester: only two plain readers or two "
			"shared misses share; others wait and are granted on release");

	for (hi = 0; hi < 3; hi++) {
		for (xi = 0; xi < 3; xi++) {
			int line = hi * 3 + xi;
			bool compat = hi == xi && modes[hi] != OCF_WRITE;

			dlock(c, &h, modes[hi], line);
			assert_int_equal(lbyte(c, line), first[hi]);
			dlock(c, &x, modes[xi], line);
			assert_int_equal(granted(&x), compat);
			assert_int_equal(ocf_alock_waitlist_count(c), compat ? 0 : 1);
			assert_int_equal(lbyte(c, line), compat ?
					(uint8_t)(first[hi] + 1) : first[hi]);

			dunlock(c, &h);
			assert_true(granted(&x));
			assert_int_equal(lbyte(c, line), first[xi]);
			dunlock(c, &x);
			assert_int_equal(lbyte(c, line), BYTE_IDLE);
		}
	}

	det_fini(c);
}

static struct dreq *alloc_reqs(unsigned n)
{
	return calloc(n, sizeof(struct dreq));
}

static void alock_cap_plain_readers(void **state)
{
	struct ocf_alock *c = det_init();
	struct dreq *d = alloc_reqs(RD_CAP + 3);
	int i;

	print_test_description("127 plain readers share a line, the 128th waits");

	for (i = 0; i < RD_CAP; i++)
		dlock(c, &d[i], OCF_READ, 4);
	assert_int_equal(lbyte(c, 4), BYTE_RD(RD_CAP));
	dlock(c, &d[RD_CAP], OCF_READ, 4);
	dlock(c, &d[RD_CAP + 1], OCF_READ, 4);
	assert_false(granted(&d[RD_CAP]));
	assert_false(granted(&d[RD_CAP + 1]));
	assert_int_equal(ocf_alock_waitlist_count(c), 2);
	assert_int_equal(lbyte(c, 4), BYTE_RD(RD_CAP));

	/* one release admits one waiter, in order */
	dunlock(c, &d[0]);
	assert_true(granted(&d[RD_CAP]));
	assert_false(granted(&d[RD_CAP + 1]));
	assert_int_equal(lbyte(c, 4), BYTE_RD(RD_CAP));
	dunlock(c, &d[1]);
	assert_true(granted(&d[RD_CAP + 1]));
	assert_int_equal(lbyte(c, 4), BYTE_RD(RD_CAP));

	for (i = 2; i < RD_CAP + 2; i++)
		dunlock(c, &d[i]);
	assert_int_equal(lbyte(c, 4), BYTE_IDLE);

	free(d);
	det_fini(c);
}

static void alock_cap_shared_miss(void **state)
{
	struct ocf_alock *c = det_init();
	struct dreq *d = alloc_reqs(MISS_CAP + 3);
	int i;

	print_test_description("126 shared misses share a line, the 127th waits "
			"(0xff stays the writer)");

	for (i = 0; i < MISS_CAP; i++)
		dlock(c, &d[i], OCF_ALOCK_RD_MISS, 5);
	assert_int_equal(lbyte(c, 5), BYTE_MISS(MISS_CAP));
	assert_int_equal(lbyte(c, 5), 0xfe);
	dlock(c, &d[MISS_CAP], OCF_ALOCK_RD_MISS, 5);
	dlock(c, &d[MISS_CAP + 1], OCF_ALOCK_RD_MISS, 5);
	assert_false(granted(&d[MISS_CAP]));
	assert_false(granted(&d[MISS_CAP + 1]));
	assert_int_equal(lbyte(c, 5), 0xfe);

	dunlock(c, &d[0]);
	assert_true(granted(&d[MISS_CAP]));
	assert_false(granted(&d[MISS_CAP + 1]));
	assert_int_equal(lbyte(c, 5), 0xfe);
	dunlock(c, &d[1]);
	assert_true(granted(&d[MISS_CAP + 1]));
	assert_int_equal(lbyte(c, 5), 0xfe);

	for (i = 2; i < MISS_CAP + 2; i++)
		dunlock(c, &d[i]);
	assert_int_equal(lbyte(c, 5), BYTE_IDLE);

	free(d);
	det_fini(c);
}

#define ORDER(a, b)	assert_true(granted(a) && granted(b) && (a)->grant < (b)->grant)

static void alock_fifo_behind_writer(void **state)
{
	struct ocf_alock *c = det_init();
	struct dreq w0, m1, r1, r2, w1, m2;

	print_test_description("Queue [RD_MISS, RD, RD, WR, RD_MISS] behind a writer: "
			"exact grant order on each release");

	dlock(c, &w0, OCF_WRITE, 6);
	dlock(c, &m1, OCF_ALOCK_RD_MISS, 6);
	dlock(c, &r1, OCF_READ, 6);
	dlock(c, &r2, OCF_READ, 6);
	dlock(c, &w1, OCF_WRITE, 6);
	dlock(c, &m2, OCF_ALOCK_RD_MISS, 6);
	assert_int_equal(ocf_alock_waitlist_count(c), 5);
	assert_int_equal(lbyte(c, 6), BYTE_WR);

	dunlock(c, &w0);
	assert_true(granted(&m1));
	assert_false(granted(&r1) || granted(&r2) || granted(&w1) || granted(&m2));
	assert_int_equal(lbyte(c, 6), BYTE_MISS(1));

	dunlock(c, &m1);
	assert_true(granted(&r1) && granted(&r2));
	ORDER(&r1, &r2);
	assert_false(granted(&w1) || granted(&m2));
	assert_int_equal(lbyte(c, 6), BYTE_RD(2));

	dunlock(c, &r1);
	assert_false(granted(&w1));
	assert_int_equal(lbyte(c, 6), BYTE_RD(1));
	dunlock(c, &r2);
	assert_true(granted(&w1));
	assert_false(granted(&m2));
	assert_int_equal(lbyte(c, 6), BYTE_WR);

	dunlock(c, &w1);
	assert_true(granted(&m2));
	assert_int_equal(lbyte(c, 6), BYTE_MISS(1));
	dunlock(c, &m2);
	assert_int_equal(lbyte(c, 6), BYTE_IDLE);

	ORDER(&m1, &r1);
	ORDER(&r2, &w1);
	ORDER(&w1, &m2);

	det_fini(c);
}

static void alock_fifo_no_join_past_waiter(void **state)
{
	struct ocf_alock *c = det_init();
	struct dreq h, w, m, r;

	print_test_description("A compatible request does not join past a queued "
			"writer or other-class reader");

	/* shared-miss holder; WR, RD_MISS, RD queue in this order */
	dlock(c, &h, OCF_ALOCK_RD_MISS, 7);
	dlock(c, &w, OCF_WRITE, 7);
	dlock(c, &m, OCF_ALOCK_RD_MISS, 7);
	dlock(c, &r, OCF_READ, 7);
	assert_false(granted(&w) || granted(&m) || granted(&r));
	assert_int_equal(lbyte(c, 7), BYTE_MISS(1));
	dunlock(c, &h);
	assert_true(granted(&w));
	assert_false(granted(&m) || granted(&r));
	dunlock(c, &w);
	assert_true(granted(&m));
	assert_false(granted(&r));
	assert_int_equal(lbyte(c, 7), BYTE_MISS(1));
	dunlock(c, &m);
	assert_true(granted(&r));
	assert_int_equal(lbyte(c, 7), BYTE_RD(1));
	dunlock(c, &r);

	/* two plain readers hold; RD_MISS queues; a later RD queues behind it */
	{
		struct dreq h1, h2;

		dlock(c, &h1, OCF_READ, 8);
		dlock(c, &h2, OCF_READ, 8);
		dlock(c, &m, OCF_ALOCK_RD_MISS, 8);
		dlock(c, &r, OCF_READ, 8);
		assert_false(granted(&m) || granted(&r));
		dunlock(c, &h1);
		assert_false(granted(&m) || granted(&r));
		assert_int_equal(lbyte(c, 8), BYTE_RD(1));
		dunlock(c, &h2);
		assert_true(granted(&m));
		assert_false(granted(&r));
		dunlock(c, &m);
		assert_true(granted(&r));
		dunlock(c, &r);
	}

	det_fini(c);
}

static void alock_downgrade_grants_miss_prefix(void **state)
{
	struct ocf_alock *c = det_init();
	struct dreq w0, m1, m2, r1, m3;

	print_test_description("Downgrade of a writer: queued [RD_MISS, RD_MISS, RD, "
			"RD_MISS] grants only the RD_MISS prefix");

	dlock(c, &w0, OCF_WRITE, 9);
	dlock(c, &m1, OCF_ALOCK_RD_MISS, 9);
	dlock(c, &m2, OCF_ALOCK_RD_MISS, 9);
	dlock(c, &r1, OCF_READ, 9);
	dlock(c, &m3, OCF_ALOCK_RD_MISS, 9);
	assert_int_equal(lbyte(c, 9), BYTE_WR);

	ocf_alock_downgrade_one_wr_to_rd_miss(c, 9);
	assert_true(granted(&m1) && granted(&m2));
	ORDER(&m1, &m2);
	assert_false(granted(&r1) || granted(&m3));
	assert_int_equal(lbyte(c, 9), BYTE_MISS(3));
	check_waiters_imply_held(c);

	/* the old writer now unlocks as a shared-miss holder */
	w0.released = true;
	ocf_req_unlock_rd(c, &w0.r);
	assert_int_equal(lbyte(c, 9), BYTE_MISS(2));
	dunlock(c, &m1);
	assert_false(granted(&r1));
	dunlock(c, &m2);
	assert_true(granted(&r1));
	assert_false(granted(&m3));
	assert_int_equal(lbyte(c, 9), BYTE_RD(1));
	dunlock(c, &r1);
	assert_true(granted(&m3));
	dunlock(c, &m3);

	det_fini(c);
}

static void alock_downgrade_no_waiters_or_reader_first(void **state)
{
	struct ocf_alock *c = det_init();
	struct dreq w0, r1, m1;

	print_test_description("Downgrade with no waiters, and with a reader at the head");

	dlock(c, &w0, OCF_WRITE, 10);
	ocf_alock_downgrade_one_wr_to_rd_miss(c, 10);
	assert_int_equal(lbyte(c, 10), BYTE_MISS(1));
	assert_true(ocf_alock_is_sole_rd_miss(c, 10));
	w0.released = true;
	ocf_req_unlock_rd(c, &w0.r);
	assert_int_equal(lbyte(c, 10), BYTE_IDLE);

	dlock(c, &w0, OCF_WRITE, 10);
	dlock(c, &r1, OCF_READ, 10);
	dlock(c, &m1, OCF_ALOCK_RD_MISS, 10);
	ocf_alock_downgrade_one_wr_to_rd_miss(c, 10);
	assert_false(granted(&r1) || granted(&m1));
	assert_int_equal(lbyte(c, 10), BYTE_MISS(1));
	assert_false(ocf_alock_is_sole_rd_miss(c, 10));
	w0.released = true;
	ocf_req_unlock_rd(c, &w0.r);
	assert_true(granted(&r1));
	assert_false(granted(&m1));
	dunlock(c, &r1);
	assert_true(granted(&m1));
	dunlock(c, &m1);

	det_fini(c);
}

static void alock_downgrade_cap(void **state)
{
	enum { N = 130 };
	struct ocf_alock *c = det_init();
	struct dreq w0;
	struct dreq *m = alloc_reqs(N);
	int i, n_granted = 0, next;

	print_test_description("Downgrade with more queued shared misses than the "
			"class holds: up to the cap, the rest wait");

	dlock(c, &w0, OCF_WRITE, 11);
	for (i = 0; i < N; i++)
		dlock(c, &m[i], OCF_ALOCK_RD_MISS, 11);
	ocf_alock_downgrade_one_wr_to_rd_miss(c, 11);
	for (i = 0; i < N; i++)
		n_granted += granted(&m[i]);
	assert_int_equal(n_granted, MISS_CAP - 1);	/* the old writer holds one */
	assert_int_equal(lbyte(c, 11), 0xfe);
	for (i = 0; i < MISS_CAP - 1; i++)
		assert_true(granted(&m[i]));
	next = MISS_CAP - 1;
	assert_false(granted(&m[next]));

	w0.released = true;
	ocf_req_unlock_rd(c, &w0.r);
	assert_true(granted(&m[next]));
	assert_false(granted(&m[next + 1]));
	assert_int_equal(lbyte(c, 11), 0xfe);

	for (i = 0; i < N; i++) {
		if (!granted(&m[i]))
			break;
		dunlock(c, &m[i]);
	}
	/* granted ones were released in order; the rest were granted meanwhile */
	for (; i < N; i++)
		dunlock(c, &m[i]);
	assert_int_equal(lbyte(c, 11), BYTE_IDLE);

	free(m);
	det_fini(c);
}

static void alock_is_sole_rd_miss(void **state)
{
	struct ocf_alock *c = det_init();
	struct dreq a, b, x;

	print_test_description("ocf_alock_is_sole_rd_miss: one shared-miss holder, no waiters");

	assert_false(ocf_alock_is_sole_rd_miss(c, 12));

	dlock(c, &a, OCF_ALOCK_RD_MISS, 12);
	assert_true(ocf_alock_is_sole_rd_miss(c, 12));
	dlock(c, &b, OCF_ALOCK_RD_MISS, 12);
	assert_false(ocf_alock_is_sole_rd_miss(c, 12));
	dunlock(c, &b);
	assert_true(ocf_alock_is_sole_rd_miss(c, 12));
	dlock(c, &x, OCF_WRITE, 12);
	assert_false(granted(&x));
	assert_false(ocf_alock_is_sole_rd_miss(c, 12));	/* a waiter */
	dunlock(c, &a);
	assert_true(granted(&x));
	assert_false(ocf_alock_is_sole_rd_miss(c, 12));	/* a writer */
	dunlock(c, &x);

	dlock(c, &a, OCF_READ, 12);
	assert_false(ocf_alock_is_sole_rd_miss(c, 12));	/* a plain reader */
	dunlock(c, &a);

	/* waiters on another line do not matter */
	dlock(c, &a, OCF_ALOCK_RD_MISS, 12);
	dlock(c, &b, OCF_WRITE, 13);
	dlock(c, &x, OCF_READ, 13);
	assert_true(ocf_alock_is_sole_rd_miss(c, 12));
	dunlock(c, &b);
	dunlock(c, &x);
	dunlock(c, &a);

	det_fini(c);
}

/* A queued waiter is abandoned (the request's lock attempt failed elsewhere) */
static void abandon(struct ocf_alock *c, struct dreq *d)
{
	ocf_alock_waitlist_remove_entry(c, &d->r, d->line, 0, d->mode);
	/* the lock attempt's own bookkeeping, as in ocf_alock_lock() on error */
	env_atomic_set(&d->r.lock_remaining, 0);
	env_atomic_dec(&c->waiting);
	d->released = true;
	check_waiters_imply_held(c);
}

static void alock_remove_queued_head_writer(void **state)
{
	struct ocf_alock *c = det_init();
	struct dreq h, w, r1, r2;

	print_test_description("Removing a queued head writer with readers behind it: "
			"they stay queued until a release grants them");

	dlock(c, &h, OCF_READ, 14);
	dlock(c, &w, OCF_WRITE, 14);
	dlock(c, &r1, OCF_READ, 14);	/* does not join past the writer */
	dlock(c, &r2, OCF_READ, 14);
	assert_false(granted(&r1) || granted(&r2));

	abandon(c, &w);
	assert_false(granted(&w));
	assert_false(granted(&r1) || granted(&r2));
	assert_int_equal(lbyte(c, 14), BYTE_RD(1));
	assert_false(ocf_alock_waitlist_is_empty(c, 14));

	dunlock(c, &h);
	assert_true(granted(&r1) && granted(&r2));
	ORDER(&r1, &r2);
	assert_int_equal(lbyte(c, 14), BYTE_RD(2));
	dunlock(c, &r1);
	dunlock(c, &r2);

	/* same with a shared-miss holder and shared-miss waiters behind */
	dlock(c, &h, OCF_ALOCK_RD_MISS, 14);
	dlock(c, &w, OCF_WRITE, 14);
	dlock(c, &r1, OCF_ALOCK_RD_MISS, 14);
	dlock(c, &r2, OCF_ALOCK_RD_MISS, 14);
	abandon(c, &w);
	assert_false(granted(&r1) || granted(&r2));
	assert_int_equal(lbyte(c, 14), BYTE_MISS(1));
	dunlock(c, &h);
	assert_true(granted(&r1) && granted(&r2));
	assert_int_equal(lbyte(c, 14), BYTE_MISS(2));
	dunlock(c, &r1);
	dunlock(c, &r2);

	det_fini(c);
}

static void alock_remove_middle_and_granted(void **state)
{
	struct ocf_alock *c = det_init();
	struct dreq h, a, b, c3;

	print_test_description("Removing a middle waiter keeps the order of the rest; "
			"removing a granted entry unlocks it and grants");

	dlock(c, &h, OCF_WRITE, 15);
	dlock(c, &a, OCF_READ, 15);
	dlock(c, &b, OCF_WRITE, 15);
	dlock(c, &c3, OCF_READ, 15);
	abandon(c, &b);
	dunlock(c, &h);
	assert_true(granted(&a) && granted(&c3));
	ORDER(&a, &c3);

	/* a is granted: removing it is an unlock */
	ocf_alock_waitlist_remove_entry(c, &a.r, 15, 0, OCF_READ);
	a.released = true;
	assert_int_equal(lbyte(c, 15), BYTE_RD(1));
	assert_false(ocf_alock_is_index_locked(c, &a.r, 0));
	dunlock(c, &c3);

	/* removing a request that is not queued is harmless */
	ocf_alock_waitlist_remove_entry(c, &b.r, 15, 0, OCF_WRITE);
	assert_int_equal(lbyte(c, 15), BYTE_IDLE);

	det_fini(c);
}

/* ------------------------------------------------------------------------
 * Randomized multi-thread test: all three modes on multi-line requests
 * ---------------------------------------------------------------------- */

unsigned long long progress;
pthread_cond_t prog_cond = PTHREAD_COND_INITIALIZER;
pthread_mutex_t prog_mutex = PTHREAD_MUTEX_INITIALIZER;

struct test_req {
	struct ocf_request r;
	struct ocf_map_info map[TEST_MAX_MAP_SIZE];
	uint8_t alock_map[TEST_MAX_MAP_SIZE];
	pthread_cond_t completion;
	pthread_mutex_t completion_mutex;
	bool finished;
};

static void req_async_lock_callback(struct ocf_request *req)
{
	struct test_req* treq = (struct test_req *)req;

	pthread_mutex_lock(&treq->completion_mutex);
	treq->finished = true;
	pthread_cond_signal(&treq->completion);
	pthread_mutex_unlock(&treq->completion_mutex);
}

static bool req_lock_sync(struct ocf_alock *c, struct ocf_request *req,
		int (*pfn)(struct ocf_alock *c, struct ocf_request *req,
				void (*cmpl)(struct ocf_request *req)),
		volatile int *finish)
{
	struct test_req* treq = (struct test_req *)req;
	int result;

	treq->finished = false;

	result = pfn(c, req, req_async_lock_callback);
	assert(result >= 0);

	if (result == OCF_LOCK_ACQUIRED)
		return true;

	pthread_mutex_lock(&treq->completion_mutex);
	while (!treq->finished && !*finish) {
		pthread_cond_wait(&treq->completion,
			&treq->completion_mutex);
	}
	pthread_mutex_unlock(&treq->completion_mutex);

	return treq->finished;
}

/* Holders per line and class, kept by the thread that owns the request
 * (callbacks may run on the thread that unlocks). A holder counts itself in,
 * then looks at the other classes: of two incompatible holders at least one
 * sees the other, whatever the interleaving. */
struct line_track {
	int plain;
	int miss;
	int wr;
};

static struct line_track *track;
static int violations;
static unsigned long long mode_grants[3];
static int max_plain, max_miss;

static void violation(const char *what, unsigned line, int a, int b, int c)
{
	__atomic_fetch_add(&violations, 1, __ATOMIC_SEQ_CST);
	print_message("VIOLATION %s line %u: plain %d miss %d wr %d\n",
			what, line, a, b, c);
}

static void track_enter(int mode, unsigned line)
{
	struct line_track *t = &track[line];
	int p, m, w;

	if (mode == OCF_READ) {
		__atomic_fetch_add(&t->plain, 1, __ATOMIC_SEQ_CST);
	} else if (mode == OCF_ALOCK_RD_MISS) {
		__atomic_fetch_add(&t->miss, 1, __ATOMIC_SEQ_CST);
	} else {
		__atomic_fetch_add(&t->wr, 1, __ATOMIC_SEQ_CST);
	}

	p = __atomic_load_n(&t->plain, __ATOMIC_SEQ_CST);
	m = __atomic_load_n(&t->miss, __ATOMIC_SEQ_CST);
	w = __atomic_load_n(&t->wr, __ATOMIC_SEQ_CST);

	if (p > max_plain)
		max_plain = p;	/* racy, informational */
	if (m > max_miss)
		max_miss = m;

	if (p > RD_CAP || m > MISS_CAP || w > 1)
		violation("count over the cap", line, p, m, w);
	if (mode == OCF_READ && (m || w))
		violation("plain reader with a shared miss or writer", line, p, m, w);
	if (mode == OCF_ALOCK_RD_MISS && (p || w))
		violation("shared miss with a plain reader or writer", line, p, m, w);
	if (mode == OCF_WRITE && (p || m || w > 1))
		violation("writer with another holder", line, p, m, w);
}

static void track_leave(int mode, unsigned line)
{
	struct line_track *t = &track[line];

	if (mode == OCF_READ)
		__atomic_fetch_sub(&t->plain, 1, __ATOMIC_SEQ_CST);
	else if (mode == OCF_ALOCK_RD_MISS)
		__atomic_fetch_sub(&t->miss, 1, __ATOMIC_SEQ_CST);
	else
		__atomic_fetch_sub(&t->wr, 1, __ATOMIC_SEQ_CST);
}

struct thread_ctx
{
	pthread_t t;
	struct ocf_alock *c;
	unsigned num_iterations;
	unsigned clines;
	unsigned max_io_size;
	unsigned hold_us;
	unsigned seed;
	unsigned pct_rd, pct_miss;	/* the rest writes */
	volatile int finished;
	volatile int terminated;
	struct test_req treq;
};

static int pick_mode(struct thread_ctx *ctx)
{
	unsigned p = rand_r(&ctx->seed) % 100;

	if (p < ctx->pct_rd)
		return OCF_READ;
	if (p < ctx->pct_rd + ctx->pct_miss)
		return OCF_ALOCK_RD_MISS;
	return OCF_WRITE;
}

static void shuffle_r(unsigned *array, unsigned size, unsigned *seed)
{
	int i, j;
	unsigned tmp;

	for (i = size - 1; i >= 0; i--) {
		j = rand_r(seed) % (i + 1);

		tmp = array[i];
		array[i] = array[j];
		array[j] = tmp;
	}
}

static void hold(struct thread_ctx *ctx)
{
	if (ctx->hold_us)
		usleep(rand_r(&ctx->seed) % ctx->hold_us);
}

static void *mthread(void *_ctx)
{
	struct thread_ctx *ctx = _ctx;
	struct ocf_alock *c = ctx->c;
	struct ocf_request *req = &ctx->treq.r;
	unsigned i, cline, line;
	unsigned *permutation;
	int mode;
	bool locked;
	int (*lock_pfn)(struct ocf_alock *c, struct ocf_request *req,
				void (*cmpl)(struct ocf_request *req));
	unsigned max_io_size = min(min(TEST_MAX_MAP_SIZE, ctx->clines), ctx->max_io_size);

	ctx->treq.r.map = ctx->treq.map;
	ctx->treq.r.alock_status = ctx->treq.alock_map;
	pthread_cond_init(&ctx->treq.completion, NULL);
	pthread_mutex_init(&ctx->treq.completion_mutex, NULL);

	permutation = malloc(ctx->clines * sizeof(unsigned));
	for (i = 0; i < ctx->clines; i++)
		permutation[i] = i;

	i = ctx->num_iterations;
	while (i-- && !ctx->terminated) {
		mode = pick_mode(ctx);

		if (rand_r(&ctx->seed) % 5) {
			shuffle_r(permutation, ctx->clines, &ctx->seed);
			req->core_line_count = (rand_r(&ctx->seed) % max_io_size) + 1;

			for (cline = 0; cline < req->core_line_count; cline++) {
				req->map[cline].core_id = 0;
				req->map[cline].core_line = 0;
				req->map[cline].coll_idx = permutation[cline];
				req->map[cline].status = LOOKUP_HIT;
			}

			lock_pfn = mode == OCF_WRITE ? ocf_req_async_lock_wr :
				mode == OCF_READ ? ocf_req_async_lock_rd :
				ocf_req_async_lock_rd_miss;

			if (req_lock_sync(c, req, lock_pfn, &ctx->terminated)) {
				for (cline = 0; cline < req->core_line_count; cline++)
					track_enter(mode, req->map[cline].coll_idx);
				__atomic_fetch_add(&mode_grants[mode], 1, __ATOMIC_SEQ_CST);
				hold(ctx);
				for (cline = 0; cline < req->core_line_count; cline++)
					track_leave(mode, req->map[cline].coll_idx);
				if (mode == OCF_WRITE)
					ocf_req_unlock_wr(c, req);
				else
					ocf_req_unlock_rd(c, req);
				usleep(rand_r(&ctx->seed) % 100);
			}
		} else {
			line = rand_r(&ctx->seed) % ctx->clines;
			if (mode == OCF_WRITE)
				locked = ocf_cache_line_try_lock_wr(c, line);
			else if (mode == OCF_READ)
				locked = ocf_cache_line_try_lock_rd(c, line);
			else
				locked = ocf_alock_trylock_entry_rd_miss_idle(c, line);

			if (locked) {
				track_enter(mode, line);
				__atomic_fetch_add(&mode_grants[mode], 1, __ATOMIC_SEQ_CST);
				hold(ctx);
				track_leave(mode, line);
				if (mode == OCF_WRITE)
					ocf_cache_line_unlock_wr(c, line);
				else
					ocf_cache_line_unlock_rd(c, line);
			}
		}

		pthread_mutex_lock(&prog_mutex);
		progress++;
		pthread_cond_signal(&prog_cond);
		pthread_mutex_unlock(&prog_mutex);
	}

	free(permutation);
	ctx->finished = 1;

	return NULL;
}

static void mixed_test(unsigned num_threads, unsigned num_iterations,
		unsigned clines, unsigned max_io_size, unsigned hold_us,
		unsigned pct_rd, unsigned pct_miss)
{
	struct ocf_alock *c = NULL;
	struct thread_ctx *threads;
	unsigned i;
	time_t t;
	char desc[1024];
	unsigned randseed = (unsigned) time(&t);
	unsigned last_progress = 0, curr_progress = 0;
	struct timespec ts;
	int result;
	bool deadlocked = false;
	unsigned timeout_s = max_io_size / 10 + 5;

	snprintf(desc, sizeof(desc), "three-mode cacheline lock: threads %u "
		"iterations %u cache size %u max io size %u hold %u us "
		"rd/miss/wr %u/%u/%u%% randseed %u\n", num_threads,
		num_iterations, clines, max_io_size, hold_us, pct_rd, pct_miss,
		100 - pct_rd - pct_miss, randseed);
	print_test_description(desc);

	progress = 0;
	violations = 0;
	memset(mode_grants, 0, sizeof(mode_grants));
	max_plain = max_miss = 0;
	track = calloc(clines, sizeof(*track));

	threads = calloc(num_threads, sizeof(threads[0]));

	assert_int_equal(0, ocf_cache_line_concurrency_init(&c, clines, NULL));

	for (i = 0; i < num_threads; i++) {
		threads[i].c = c;
		threads[i].num_iterations = num_iterations;
		threads[i].clines = clines;
		threads[i].max_io_size = max_io_size;
		threads[i].hold_us = hold_us;
		threads[i].seed = randseed + i * 7919;
		threads[i].pct_rd = pct_rd;
		threads[i].pct_miss = pct_miss;
		pthread_create(&threads[i].t, NULL, mthread, &threads[i]);
	}

	/* wait while the threads make progress */
	do {
		clock_gettime(CLOCK_REALTIME, &ts);
		ts.tv_sec += timeout_s;
		do {
			last_progress = curr_progress;
			pthread_mutex_lock(&prog_mutex);
			result = pthread_cond_timedwait(&prog_cond,
				&prog_mutex, &ts);
			curr_progress = progress;
			pthread_mutex_unlock(&prog_mutex);
		} while (!result && curr_progress == last_progress);
	} while (last_progress != curr_progress);

	for (i = 0; i < num_threads; i++) {
		if (!threads[i].finished) {
			print_message("deadlocked: thread %u\n", i);
			deadlocked = true;
		}
	}

	if (deadlocked) {
		/* wake the stuck threads */
		for (i = 0; i < num_threads; i++) {
			threads[i].terminated = 1;
			pthread_mutex_lock(&threads[i].treq.completion_mutex);
			pthread_cond_signal(&threads[i].treq.completion);
			pthread_mutex_unlock(&threads[i].treq.completion_mutex);
		}
	}

	for (i = 0; i < num_threads; i++)
		pthread_join(threads[i].t, NULL);

	assert_int_equal((int)deadlocked, 0);
	assert_int_equal(violations, 0);

	/* all requests completed: nothing is held or queued */
	assert_int_equal(ocf_alock_waitlist_count(c), 0);
	for (i = 0; i < clines; i++) {
		assert_int_equal(lbyte(c, i), BYTE_IDLE);
		assert_true(ocf_alock_waitlist_is_empty(c, i));
		assert_int_equal(track[i].plain + track[i].miss + track[i].wr, 0);
	}
	/* every mode that was asked for was granted */
	if (pct_rd)
		assert_true(mode_grants[OCF_READ] > 0);
	if (pct_miss)
		assert_true(mode_grants[OCF_ALOCK_RD_MISS] > 0);
	if (pct_rd + pct_miss < 100)
		assert_true(mode_grants[OCF_WRITE] > 0);
	print_message("grants: rd %llu miss %llu wr %llu, most holders at once: "
			"plain %d shared-miss %d\n", mode_grants[OCF_READ],
			mode_grants[OCF_ALOCK_RD_MISS], mode_grants[OCF_WRITE],
			max_plain, max_miss);

	ocf_cache_line_concurrency_deinit(&c);

	free(track);
	free(threads);
}

static void alock_modes_random01(void **state)
{
	mixed_test(8, 5000, 16, 8, 200, 34, 33);
}

static void alock_modes_random02(void **state)
{
	mixed_test(64, 1000, 16, 8, 300, 34, 33);
}

static void alock_modes_random03(void **state)
{
	mixed_test(64, 1000, 128, 32, 300, 40, 40);
}

static void alock_modes_random04(void **state)
{
	/* few writers, one hot line pair: the lines fill up */
	mixed_test(48, 300, 2, 2, 1000, 45, 50);
}

static void alock_modes_random05(void **state)
{
	/* many threads on one line with long holds, writers rare: the holder
	 * counts get high (the caps themselves are asserted by the
	 * deterministic tests; the maximum seen is printed) */
	mixed_test(160, 30, 1, 1, 20000, 48, 48);
}

static void alock_modes_random06(void **state)
{
	/* only plain readers: up to 127 may hold the line at once */
	mixed_test(200, 4, 1, 1, 80000, 100, 0);
}

static void alock_modes_random07(void **state)
{
	/* only shared misses: up to 126 may hold the line at once */
	mixed_test(200, 4, 1, 1, 80000, 0, 100);
}

int main(void)
{
	const struct CMUnitTest tests[] = {
		cmocka_unit_test(alock_idle_to_held_and_back),
		cmocka_unit_test(alock_fast_trylocks),
		cmocka_unit_test(alock_compat_matrix),
		cmocka_unit_test(alock_cap_plain_readers),
		cmocka_unit_test(alock_cap_shared_miss),
		cmocka_unit_test(alock_fifo_behind_writer),
		cmocka_unit_test(alock_fifo_no_join_past_waiter),
		cmocka_unit_test(alock_downgrade_grants_miss_prefix),
		cmocka_unit_test(alock_downgrade_no_waiters_or_reader_first),
		cmocka_unit_test(alock_downgrade_cap),
		cmocka_unit_test(alock_is_sole_rd_miss),
		cmocka_unit_test(alock_remove_queued_head_writer),
		cmocka_unit_test(alock_remove_middle_and_granted),
		cmocka_unit_test(alock_modes_random01),
		cmocka_unit_test(alock_modes_random02),
		cmocka_unit_test(alock_modes_random03),
		cmocka_unit_test(alock_modes_random04),
		cmocka_unit_test(alock_modes_random05),
		cmocka_unit_test(alock_modes_random06),
		cmocka_unit_test(alock_modes_random07)
	};

	print_message("Cache line lock modes: state machine, FIFO grants, "
			"random three-mode concurrency\n");

	return cmocka_run_group_tests(tests, NULL, NULL);
}
