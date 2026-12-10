/*
 * SPDX-License-Identifier: BSD-3-Clause
 */

#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "ocf/ocf.h"

int ocf_test_cline_hold(ocf_cache_t cache, uint32_t line);
int ocf_test_cline_drop_hold(ocf_cache_t cache, uint32_t line);
void ocf_test_cline_wake_waiters(ocf_cache_t cache, uint32_t line);
bool ocf_test_cline_waiters(ocf_cache_t cache, uint32_t line);
bool ocf_test_cline_hot(ocf_cache_t cache, uint32_t line);
int64_t ocf_test_lookup_cline(ocf_cache_t cache, ocf_core_id_t core_id,
		uint64_t core_line);
uint32_t ocf_test_lru_list_of(uint32_t line);
uint32_t ocf_test_part_max_size(ocf_cache_t cache, ocf_part_id_t part_id);
uint32_t ocf_test_cline_lock_waiting(ocf_cache_t cache);

/* Line state scan for the shared read-miss lock tests */
struct ocf_test_scan {
	uint32_t lines;          /* cache lines in total */
	uint32_t busy;           /* lines whose lock byte is not 0 (any core) */
	uint32_t waiters;        /* lines with queued lock waiters */
	uint32_t mapped;         /* lines mapped to the core */
	uint32_t mapped_invalid; /* of those, with no valid sector */
	uint32_t mapped_valid;   /* of those, with any valid sector */
	uint32_t mapped_dirty;   /* of those, with any dirty sector */
};

void ocf_test_scan_lines(ocf_cache_t cache, ocf_core_id_t core_id,
		struct ocf_test_scan *out);
int ocf_test_cline_lock_state(ocf_cache_t cache, uint32_t line);
/* Fills valid[] and dirty[] (one byte per sector); returns sectors per line */
int ocf_test_line_bits(ocf_cache_t cache, uint32_t line, uint8_t *valid,
		uint8_t *dirty);
