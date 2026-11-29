/*
 * Copyright(c) 2012-2021 Intel Corporation
 * SPDX-License-Identifier: BSD-3-Clause
 */

#ifndef ENGINE_INV_H_
#define ENGINE_INV_H_

/* Purge the request range from the cache, except for dirty sectors */
void ocf_engine_invalidate(struct ocf_request *req);

#endif /* ENGINE_INV_H_ */
