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
