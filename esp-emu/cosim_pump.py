"""Bindings for world/cosim_pump.cpp, which reads ESP-EMU's co-simulation socket.

ESP-EMU sends its clock to every client about 1,000 times per emulated second.
The compiled pump takes those, so Python wakes only for what needs a decision.
ESP-EMU runs on Linux and macOS only, and so does the pump.
"""

import ctypes as ct
import struct

CLOSED, IDLE, OTHER, FRAME, DUE = range(5)  # emu::PumpStop


class View(ct.Structure):
    _fields_ = [("sim_ns", ct.c_uint64), ("body", ct.c_void_p), ("body_size", ct.c_size_t)]


class Pump:
    """One co-simulation connection. `view.sim_ns` is the emulated time reached so far."""

    def __init__(self, library):
        self.lib = ct.CDLL(str(library))
        if not hasattr(self.lib, "cosim_create"):
            raise RuntimeError("ESP-EMU co-simulation needs Linux or macOS")
        view = ct.POINTER(View)
        waiting = [ct.c_int, ct.POINTER(ct.c_int), ct.c_size_t, ct.c_int]
        for name, arguments, result in (
            ("cosim_create", [], ct.c_void_p),
            ("cosim_destroy", [ct.c_void_p], None),
            ("cosim_error", [ct.c_void_p], ct.c_char_p),
            ("cosim_errno", [ct.c_void_p], ct.c_int),
            ("cosim_wait", [ct.c_void_p, *waiting, view], ct.c_int),
            ("gps_pump", [ct.c_void_p, ct.c_void_p, ct.c_int, *waiting, ct.c_char_p, ct.c_size_t, ct.c_int64,
                          view, ct.POINTER(ct.c_int64), ct.POINTER(ct.c_uint64)], ct.c_int),
        ):
            function = getattr(self.lib, name)
            function.argtypes, function.restype = arguments, result
        self.handle = self.lib.cosim_create()
        if not self.handle:
            raise MemoryError("Cannot allocate the co-simulation pump")
        self.view = View()

    def close(self):
        if self.handle:
            self.lib.cosim_destroy(self.handle)
            self.handle = None

    def _checked(self, stop):
        if stop < 0:
            text, number = self.lib.cosim_error(self.handle).decode("utf-8", errors="replace"), self.lib.cosim_errno(self.handle)
            raise OSError(number, text) if number else RuntimeError(text)
        return stop

    def wait(self, cosim, others, limit_ms):
        """Keep `view.sim_ns` current until there is something else to do."""
        fds = (ct.c_int * len(others))(*(sock.fileno() for sock in others))
        return self._checked(self.lib.cosim_wait(self.handle, cosim.fileno(), fds, len(fds), limit_ms, ct.byref(self.view)))

    def gps(self, model, cosim, uart, others, limit_ms, grant, due_utc_ns, utc_ns, sent):
        """Run the GPS model's UART. `utc_ns` and `sent` are ctypes integers, moved on in place."""
        fds = (ct.c_int * len(others))(*(sock.fileno() for sock in others))
        return self._checked(self.lib.gps_pump(
            model, self.handle, cosim.fileno(), uart.fileno(), fds, len(fds), limit_ms, grant, len(grant or b""),
            due_utc_ns, ct.byref(self.view), ct.byref(utc_ns), ct.byref(sent)))

    def message(self):
        """The protobuf message of the frame that the last call stopped at."""
        body = ct.string_at(self.view.body, self.view.body_size)
        (topic,) = struct.unpack_from("<H", body)
        return body[2 + topic:]
