#
# Copyright(c) 2026 Unvertical
# SPDX-License-Identifier: BSD-3-Clause
#

import os
import subprocess
import sys
from ctypes import memset

import pytest

from pyocf.types.cache import Cache
from pyocf.types.ctx import OcfCtx
from pyocf.types.io import Io
from pyocf.types.logger import DefaultLogger, LogLevel
from pyocf.types.volume import RamVolume, Volume, VolumeCaps, VolumeOps, VolumeProperties
from pyocf.utils import Size

ATTACH_TIMEOUT = 30
CHILD_TIMEOUT = 180

EXIT_STALLED = 2
EXIT_ATTACH_ERROR = 3
EXIT_WRITE_ZEROS = 4

FUNCTIONAL_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class AtomicRamVolume(RamVolume):
    """RAM volume with atomic writes whose discard does not zero data"""

    @classmethod
    def get_props(cls):
        if cls in Volume._props_:
            return Volume._props_[cls]

        @VolumeOps.SUBMIT_METADATA
        def _submit_metadata(io):
            raise NotImplementedError

        @VolumeOps.FORWARD_WRITE_ZEROS
        def _forward_write_zeros(volume, token, addr, nbytes):
            Volume.get_instance(volume).do_forward_write_zeros(token, addr, nbytes)

        # OCF registers an atomic volume type only with submit_metadata set
        ops = cls.get_ops()
        ops._submit_metadata = _submit_metadata
        ops._forward_write_zeros = _forward_write_zeros
        cls._callbacks = (_submit_metadata, _forward_write_zeros)

        Volume._props_[cls] = VolumeProperties(
            _name=cls.__name__.encode("ascii"),
            _volume_priv_size=0,
            _caps=VolumeCaps(_atomic_writes=1),
            _ops_=ops,
            _deinit=0,
        )
        return Volume._props_[cls]

    def __init__(self, size):
        super().__init__(size)
        self.write_zeros_calls = 0

    def do_forward_discard(self, token, addr, nbytes):
        Io.forward_end(token, 0)

    def do_forward_write_zeros(self, token, addr, nbytes):
        self.write_zeros_calls += 1
        memset(self.data_ptr + addr, 0, nbytes)
        Io.forward_end(token, 0)


def attach_atomic(discard_on_start):
    """Runs in a child process; a stalled attach can't be stopped or cleaned up"""
    ctx = OcfCtx.with_defaults(DefaultLogger(LogLevel.WARN))
    ctx.register_volume_type(AtomicRamVolume)
    device = AtomicRamVolume(Size.from_MiB(50))
    cache = Cache(owner=ctx)
    cache.start_cache()

    # The volume test finds that discard does not zero data; without it OCF
    # assumes discard_zeroes and never takes the write_zeros path
    c = cache.attach_device_async(device, perform_test=True, discard_on_start=discard_on_start)
    if not c.wait(timeout=ATTACH_TIMEOUT):
        os._exit(EXIT_STALLED)
    if c.results["error"]:
        print(f"attach error {c.results['error']}", file=sys.stderr, flush=True)
        os._exit(EXIT_ATTACH_ERROR)
    if (device.write_zeros_calls > 0) != discard_on_start:
        print(f"write_zeros calls: {device.write_zeros_calls}", file=sys.stderr, flush=True)
        os._exit(EXIT_WRITE_ZEROS)

    cache.stop()
    ctx.exit()
    # Skip interpreter shutdown: a leak report from a preloaded libasan would fail it
    os._exit(0)


@pytest.mark.parametrize("discard_on_start", [False, True])
def test_attach_atomic_volume(discard_on_start):
    """
    Attach on an atomic cache volume completes and stops cleanly. With
    discard_on_start the space after metadata is overwritten with zeros.
    """
    try:
        res = subprocess.run(
            [sys.executable, "-m", "tests.management.test_attach_atomic", str(discard_on_start)],
            cwd=FUNCTIONAL_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=CHILD_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"attach child did not exit within {CHILD_TIMEOUT}s")

    out = res.stdout.decode(errors="replace")
    assert res.returncode >= 0, f"attach child killed by signal {-res.returncode}\n{out}"
    assert res.returncode != EXIT_STALLED, f"attach did not complete in {ATTACH_TIMEOUT}s\n{out}"
    assert res.returncode != EXIT_ATTACH_ERROR, f"attach failed\n{out}"
    assert res.returncode != EXIT_WRITE_ZEROS, f"unexpected write_zeros use\n{out}"
    assert res.returncode == 0, f"attach child exited with {res.returncode}\n{out}"


if __name__ == "__main__":
    attach_atomic(sys.argv[1] == "True")
