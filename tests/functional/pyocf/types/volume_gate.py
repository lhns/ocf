#
# SPDX-License-Identifier: BSD-3-Clause
#
"""
GateVolume: wraps a volume and lets a test hold forwarded I/Os.

RamVolume completes every I/O inside the forward call, so requests never
overlap. A GateVolume keeps the forward token of an I/O that matches the hold
predicate and completes it later (forwarded to the wrapped volume, or with an
error), so a test decides when a core read or a backfill write finishes.
"""

import threading
import time
from ctypes import memset

from .io import Io, IoDir
from .shared import OcfErrorCode
from .volume import Volume


class Held:
    def __init__(self, token, rw, addr, nbytes, offset, seq):
        self.token = token
        self.rw = IoDir(rw)
        self.addr = addr
        self.nbytes = nbytes
        self.offset = offset
        self.seq = seq  # arrival order on this volume
        self.done = False

    def __repr__(self):
        return "Held(#%d %s addr=%d n=%d)" % (self.seq, self.rw.name, self.addr, self.nbytes)


class GateVolume(Volume):
    def __init__(self, vol, uuid=None, scribble=True):
        self.vol = vol
        super().__init__(uuid)
        # A failed write leaves its LBAs indeterminate on a real device: overwrite
        # the range with garbage before completing it with the error
        self.scribble = scribble
        self.mtx = threading.RLock()
        self.log = []  # (rw, addr, nbytes) of every data I/O, in arrival order
        self.held = []
        self.hold_pred = None  # f(rw, addr, nbytes) -> bool: hold instead of forward
        self.fail_pred = None  # f(rw, addr, nbytes) -> bool: complete with an I/O error
        self.max_held = 0
        self.failed = []  # (rw, addr, nbytes) completed with an error by fail_pred

    # --- Volume plumbing
    def open(self):
        ret = self.vol.open()
        if ret:
            return ret
        return super().open()

    def close(self):
        super().close()
        self.vol.close()

    def get_length(self):
        return self.vol.get_length()

    def get_max_io_size(self):
        return self.vol.get_max_io_size()

    def md5(self):
        return self.vol.md5()

    def get_copy(self):
        return self.vol.get_copy()

    def do_forward_flush(self, token):
        self.vol.do_forward_flush(token)

    def do_forward_discard(self, token, addr, nbytes):
        self.vol.do_forward_discard(token, addr, nbytes)

    def do_forward_io(self, token, rw, addr, nbytes, offset):
        with self.mtx:
            seq = len(self.log)
            self.log.append((IoDir(rw), addr, nbytes))
            if self.fail_pred and self.fail_pred(IoDir(rw), addr, nbytes):
                self.failed.append((IoDir(rw), addr, nbytes))
                self._scribble(rw, addr, nbytes)
                Io.forward_end(token, -OcfErrorCode.OCF_ERR_IO)
                return
            if self.hold_pred and self.hold_pred(IoDir(rw), addr, nbytes):
                self.held.append(Held(token, rw, addr, nbytes, offset, seq))
                self.max_held = max(self.max_held, len(self.held))
                return
        self.vol.do_forward_io(token, rw, addr, nbytes, offset)

    # --- Test control
    def hold_when(self, pred):
        with self.mtx:
            self.hold_pred = pred

    def fail_when(self, pred):
        with self.mtx:
            self.fail_pred = pred

    def stop_holding(self):
        with self.mtx:
            self.hold_pred = None

    def reset_log(self):
        with self.mtx:
            self.log = []
            self.failed = []
            self.max_held = len(self.held)

    def count(self, pred=None):
        """I/Os seen so far that match pred(rw, addr, nbytes)"""
        with self.mtx:
            return sum(1 for e in self.log if pred is None or pred(*e))

    def held_ios(self, pred=None):
        with self.mtx:
            return [h for h in self.held if pred is None or pred(h.rw, h.addr, h.nbytes)]

    def wait_held(self, n, pred=None, timeout=10.0):
        """Wait until exactly n matching I/Os are held; returns them"""
        end = time.time() + timeout
        while time.time() < end:
            cur = self.held_ios(pred)
            if len(cur) == n:
                return cur
            time.sleep(0.002)
        raise AssertionError("expected %d held I/Os, have %r" % (n, self.held_ios(pred)))

    SCRIBBLE = 0xA5

    def _scribble(self, rw, addr, nbytes):
        if self.scribble and IoDir(rw) == IoDir.WRITE:
            memset(self.vol.data_ptr + addr, self.SCRIBBLE, nbytes)

    def release(self, h, error=False, between=None):
        """
        Complete one held I/O: forward it to the wrapped volume, or fail it. A failed
        write first scribbles over its range; `between`, if given, runs after the
        scribble and before the error is reported to OCF (a read issued from it
        sees the garbage with the write not yet completed).
        """
        with self.mtx:
            assert not h.done and h in self.held
            self.held.remove(h)
            h.done = True
        if error:
            with self.mtx:
                self.failed.append((h.rw, h.addr, h.nbytes))
            self._scribble(h.rw, h.addr, h.nbytes)
            if between:
                between()
            Io.forward_end(h.token, -OcfErrorCode.OCF_ERR_IO)
        else:
            self.vol.do_forward_io(h.token, h.rw, h.addr, h.nbytes, h.offset)

    def release_all(self, order=None):
        """Release everything held, in arrival order or in the order given"""
        hs = list(order) if order is not None else sorted(self.held_ios(), key=lambda h: h.seq)
        for h in hs:
            self.release(h)
