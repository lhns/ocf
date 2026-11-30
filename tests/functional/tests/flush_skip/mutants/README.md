# Flush-skip mutation check

The flush-skip tests are only worth something if they fail when the feature
is wrong. `mutate.py` injects one known bug (a mutant) into a copy of the OCF
sources; `run_mutants.sh` rebuilds pyocf for each and runs `tests/flush_skip`.
The unmodified tree must pass, and every mutant must make at least one test
fail ("killed"). This shows that the tests catch these bugs, not that they
catch every bug.

## Running

Same prerequisites as the pyocf tests (gcc, make, zlib headers, Python 3 with
pytest, pytest-xdist, pytest-timeout, PyYAML, six). Run it where the pyocf
tests run; if your Python needs `LD_PRELOAD` (e.g. for zlib's `crc32`) to load
`libocf.so`, set it for this script too.

    tests/functional/tests/flush_skip/mutants/run_mutants.sh [mutant ...]

Without arguments it runs the unmodified tree and then every mutant
(`mutate.py --list`), a few minutes each. The checkout is not modified.
`WORKDIR` (default: a new `/tmp/flush-skip-mutants.*`) keeps the per-run
`.build`, `.mutlog` and `.log` files, `JOBS` sets `make -j` (default 4) and
`XDIST` sets `pytest -n` (default 3). The output ends with one line per run;
the exit code is non-zero if the unmodified tree failed or a mutant survived,
did not apply or did not build.

## Anchors

Mutants replace exact source text in `src/ocf_core.c` and `src/ocf_request.c`.
When that code changes, `mutate.py` fails with `MUTATE-FAILED`; update the
anchor and check that the mutant still builds and is killed.
