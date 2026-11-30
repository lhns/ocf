#
# SPDX-License-Identifier: BSD-3-Clause
#
"""
Inject one known flush-skip bug into an OCF source tree, in place.

usage: mutate.py MUTANT ROOT     (ROOT: the ocf repo root of a scratch copy)
       mutate.py --list

Every replacement is exact text that must occur once in its file. If it does
not (the code was reworded or moved), the script fails with MUTATE-FAILED
instead of producing a mutant that tests nothing; update the anchor then.
"""

import sys

T = "\t"

MUTANTS = {
    # skip every flush while the switch is on
    "always_skip": [
        ("ocf_core.c",
         "env_atomic_read(&cache->flush_skip_enabled) && done == flushed",
         "env_atomic_read(&cache->flush_skip_enabled)"),
    ],
    # a "dirty" flag cleared when a flush completes, instead of done/flushed
    "flag_clear_on_completion": [
        ("ocf_core.c",
         "env_atomic64_inc(&core->flush_skip_done);",
         "env_atomic64_set(&core->flush_skip_done, 1);"),
        ("ocf_core.c", "done == flushed) {", "done == 0) {"),
        ("ocf_core.c",
         T + "uint64_t cur = env_atomic64_read(&core->flush_skip_flushed);",
         T + "env_atomic64_set(&core->flush_skip_done, 0);\n" + T + "return;\n"
         + T + "uint64_t cur = env_atomic64_read(&core->flush_skip_flushed);"),
    ],
    # the same flag, cleared when the flush is issued
    "flag_clear_on_issue": [
        ("ocf_core.c",
         "env_atomic64_inc(&core->flush_skip_done);",
         "env_atomic64_set(&core->flush_skip_done, 1);"),
        ("ocf_core.c", "done == flushed) {", "done == 0) {"),
        ("ocf_core.c",
         T + "env_atomic64_inc(&cache->flushes_forwarded);\n" + T + "return false;",
         T + "env_atomic64_inc(&cache->flushes_forwarded);\n"
         + T + "env_atomic64_set(&core->flush_skip_done, 0);\n" + T + "return false;"),
    ],
    # writes of sequential cut-off requests are not counted
    "seq_cutoff_uncounted": [
        ("ocf_request.c",
         "if (req->core_write_counted)\n" + 3 * T + "ocf_core_flush_skip_write_done",
         "if (req->core_write_counted && !req->seq_cutoff)\n" + 3 * T
         + "ocf_core_flush_skip_write_done"),
    ],
    # discards are not counted
    "discard_uncounted": [
        ("ocf_request.c",
         "req->core_write_counted = !req->cleaner;",
         "req->core_write_counted = false;"),
    ],
    # a failed core flush still advances flushed
    "flushed_on_failure": [
        ("ocf_request.c",
         "if (!env_atomic_read(&req->core_error))\n" + 5 * T + "ocf_core_flush_skip_flushed",
         "if (1)\n" + 5 * T + "ocf_core_flush_skip_flushed"),
    ],
    # flushed advances on the first successful end of a forward that ends
    # several times (composite volume), ignoring a later failing part
    "flushed_on_first_end": [
        ("ocf_request.c",
         2 * T + "if (env_atomic_dec_return(&req->core_remaining) == 0) {\n"
         + 3 * T + "if (req->flush_skip_track) {",
         2 * T + "if (req->flush_skip_track) {\n"
         + 3 * T + "req->flush_skip_track = false;\n"
         + 3 * T + "if (!error)\n"
         + 4 * T + "ocf_core_flush_skip_flushed(req->core, req->flush_skip_gen);\n"
         + 2 * T + "}\n"
         + 2 * T + "if (env_atomic_dec_return(&req->core_remaining) == 0) {\n"
         + 3 * T + "if (req->flush_skip_track) {"),
    ],
    # a write counts as done when submitted, not when the core completed it
    "done_at_submit": [
        ("ocf_request.c",
         "req->core_write_counted = (dir == OCF_WRITE) && !req->cleaner;",
         "req->core_write_counted = false;\n" + T
         + "if (dir == OCF_WRITE && !req->cleaner)\n" + 2 * T
         + "ocf_core_flush_skip_write_done(req->core);"),
        ("ocf_request.c",
         "req->core_write_counted = !req->cleaner;",
         "req->core_write_counted = false;\n" + T + "if (!req->cleaner)\n" + 2 * T
         + "ocf_core_flush_skip_write_done(req->core);"),
    ],
    # cleaner writes are counted like user writes
    "cleaner_counted": [
        ("ocf_request.c",
         "req->core_write_counted = (dir == OCF_WRITE) && !req->cleaner;",
         "req->core_write_counted = (dir == OCF_WRITE);"),
    ],
    # flushed is overwritten instead of only moved forward
    "flushed_no_max": [
        ("ocf_core.c",
         T + "while (cur < gen) {",
         T + "if (1) {\n" + 2 * T + "env_atomic64_set(&core->flush_skip_flushed, gen);\n"
         + 2 * T + "return;\n" + T + "}\n" + T + "while (cur < gen) {"),
    ],
}


def fail(msg):
    sys.exit("MUTATE-FAILED: " + msg)


def main(argv):
    if argv[1:] == ["--list"]:
        print(" ".join(MUTANTS))
        return
    if len(argv) != 3:
        sys.exit(__doc__)
    name, root = argv[1:]
    if name not in MUTANTS:
        fail("unknown mutant %s" % name)
    for path, old, new in MUTANTS[name]:
        full = "%s/src/%s" % (root, path)
        with open(full, newline="") as f:
            text = f.read()
        if text.count(old) != 1:
            fail("%s: anchor found %d times in src/%s:\n%s"
                 % (name, text.count(old), path, old))
        with open(full, "w", newline="") as f:
            f.write(text.replace(old, new))


if __name__ == "__main__":
    main(sys.argv)
