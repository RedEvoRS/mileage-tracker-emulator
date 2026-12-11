"""Runtime WiFi off/on hook for ESP-EMU using its GDB remote protocol stub.

While WiFi is "off", sets a software breakpoint on WiFiScanClass::SSID(uint8_t)
and zeroes WiFiScanClass::_scanCount on each stop so homeApInRange() sees an
empty scan and counts E5001. Turning WiFi "on" removes the breakpoint in-place.
"""

from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
import socket
import struct
import threading
import time

SSID_SYMBOL = "_ZN13WiFiScanClass4SSIDEh"
SCAN_COUNT_SYMBOL = "_ZN13WiFiScanClass10_scanCountE"
SCAN_COUNT_SIZE = 2
BREAKPOINT_KIND = 3  # Xtensa windowed-ABI functions start with a 3-byte entry.


class GdbError(RuntimeError):
    """ELF symbol lookup or GDB remote protocol failure."""


class SymbolLookupError(GdbError):
    """Required Arduino WiFiScanClass symbols were missing or incompatible."""


class GdbProtocolError(GdbError):
    """Unexpected or malformed reply from the GDB remote stub."""


@dataclass(frozen=True)
class WifiSymbols:
    ssid_addr: int
    scan_count_addr: int


def find_wifi_symbols(elf_path):
    """Read WiFiScanClass::SSID and WiFiScanClass::_scanCount from an ELF32 file."""
    path = Path(elf_path)
    with path.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        if size < 52:
            raise SymbolLookupError(f"{path.name} is too small to be an ELF32 file")
        fh.seek(0)
        ehdr = fh.read(52)
        if ehdr[:4] != b"\x7fELF" or ehdr[4] != 1 or ehdr[5] != 1:
            raise SymbolLookupError(f"{path.name} is not a 32-bit little-endian ELF")
        (shoff,) = struct.unpack_from("<I", ehdr, 32)
        shent, shnum = struct.unpack_from("<HH", ehdr, 46)
        if shoff == 0 or shent < 40 or shoff + shent > size:
            raise SymbolLookupError(f"{path.name} has no valid section header table")
        if shnum == 0:
            fh.seek(shoff)
            shnum = struct.unpack_from("<10I", fh.read(40))[5]
        if shnum == 0 or shoff + shnum * shent > size:
            raise SymbolLookupError(f"{path.name} section header table is truncated")
        fh.seek(shoff)
        raw = fh.read(shnum * shent)
        shdrs = [struct.unpack_from("<10I", raw, i * shent) for i in range(shnum)]
        found, wanted = {}, {SSID_SYMBOL, SCAN_COUNT_SYMBOL}
        for sh in shdrs:
            if sh[1] != 2:  # SHT_SYMTAB
                continue
            sym_off, sym_size, str_idx, ent = sh[4], sh[5], sh[6], sh[9]
            if ent < 16 or not (0 < str_idx < shnum) or sym_off + sym_size > size:
                raise SymbolLookupError(f"{path.name} has a malformed .symtab section")
            str_off, str_size = shdrs[str_idx][4], shdrs[str_idx][5]
            if str_off + str_size > size:
                raise SymbolLookupError(f"{path.name} has a truncated .strtab section")
            fh.seek(sym_off)
            symtab = fh.read(sym_size)
            fh.seek(str_off)
            strtab = fh.read(str_size)
            for off in range(0, len(symtab) - 15, ent):
                st_name, st_value, st_size, _, _, st_shndx = struct.unpack_from("<IIIBBH", symtab, off)
                if st_shndx == 0 or st_value == 0 or st_name >= len(strtab):
                    continue
                end = strtab.find(b"\x00", st_name)
                name = strtab[st_name : None if end < 0 else end].decode("ascii", "replace")
                if name in wanted:
                    found[name] = (st_value, st_size)
            if len(found) == len(wanted):
                break
    missing = [n for n in (SSID_SYMBOL, SCAN_COUNT_SYMBOL) if n not in found]
    if missing:
        raise SymbolLookupError(f"missing ELF symbol(s): {', '.join(missing)}")
    count_addr, count_size = found[SCAN_COUNT_SYMBOL]
    if count_size != SCAN_COUNT_SIZE:
        raise SymbolLookupError(f"{SCAN_COUNT_SYMBOL} has size {count_size}, expected {SCAN_COUNT_SIZE}")
    return WifiSymbols(found[SSID_SYMBOL][0], count_addr)


def packet_checksum(body):
    return sum(body) & 0xFF


def encode_packet(body):
    raw = body.encode("ascii")
    return b"$" + raw + f"#{packet_checksum(raw):02x}".encode("ascii")


def is_stop_reply(body):
    return bool(body) and body[0] in ("T", "S")


class RspClient:
    """GDB Remote Serial Protocol client with ACKs, checksums and retries."""

    def __init__(self, sock, *, timeout=5.0, max_retries=3):
        self.sock, self.timeout = sock, float(timeout)
        self.max_retries = max(1, int(max_retries))
        self._buf = bytearray()
        self.pending_stops = deque()

    def _fill(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out waiting for GDB stub")
        self.sock.settimeout(remaining)
        try:
            chunk = self.sock.recv(4096)
        except socket.timeout as err:
            raise TimeoutError("timed out waiting for GDB stub") from err
        if not chunk:
            raise ConnectionError("GDB connection closed")
        self._buf.extend(chunk)

    def _read_packet_at_head(self, deadline):
        while True:
            hash_pos = self._buf.find(b"#", 1)
            next_start = self._buf.find(b"$", 1)
            if next_start > 0 and (hash_pos < 0 or next_start < hash_pos):
                del self._buf[:next_start]
                continue
            if hash_pos > 0 and len(self._buf) >= hash_pos + 3:
                body = bytes(self._buf[1:hash_pos])
                cs_raw = bytes(self._buf[hash_pos + 1 : hash_pos + 3])
                if b"$" in cs_raw:
                    del self._buf[: hash_pos + 1 + cs_raw.index(b"$")]
                    self.sock.sendall(b"-")
                    return None
                del self._buf[: hash_pos + 3]
                try:
                    valid = int(cs_raw.decode("ascii"), 16) == packet_checksum(body)
                except ValueError:
                    valid = False
                self.sock.sendall(b"+" if valid else b"-")
                return body.decode("ascii", "replace") if valid else None
            self._fill(deadline)

    def _wait_ack(self, deadline):
        while True:
            while self._buf:
                head = self._buf[0]
                if head in (ord("+"), ord("-")):
                    del self._buf[0]
                    return head == ord("+")
                if head == ord("$"):
                    pkt = self._read_packet_at_head(deadline)
                    if pkt is not None and is_stop_reply(pkt):
                        self.pending_stops.append(pkt)
                else:
                    del self._buf[0]
            self._fill(deadline)

    def _send_and_ack(self, body, timeout=None):
        frame = encode_packet(body)
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        for _ in range(self.max_retries):
            self.sock.sendall(frame)
            if self._wait_ack(deadline):
                return
        raise GdbProtocolError(f"GDB stub rejected packet {body!r}")

    def recv_packet(self, timeout=None):
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        bad = 0
        while True:
            start = self._buf.find(b"$")
            if start >= 0:
                del self._buf[:start]
                pkt = self._read_packet_at_head(deadline)
                if pkt is not None:
                    return pkt
                bad += 1
                if bad >= self.max_retries:
                    raise GdbProtocolError("too many corrupted GDB packets")
            else:
                self._buf.clear()
                self._fill(deadline)

    def command(self, body, *, allow_stop_reply=False, timeout=None):
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        self._send_and_ack(body, timeout=max(0.01, deadline - time.monotonic()))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"timed out waiting for reply to {body!r}")
            reply = self.recv_packet(timeout=remaining)
            if not allow_stop_reply and is_stop_reply(reply):
                self.pending_stops.append(reply)
                continue
            return reply

    def send_continue(self, timeout=None):
        self._send_and_ack("c", timeout=timeout)

    def wait_stop(self, timeout=None):
        if self.pending_stops:
            return self.pending_stops.popleft()
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for GDB stop")
            pkt = self.recv_packet(timeout=remaining)
            if is_stop_reply(pkt):
                return pkt


class GdbWifiHook:
    """Runner thread holding one GDB connection per ESP-EMU process."""

    def __init__(self, port, symbols, *, initial_wifi_on=True, host="127.0.0.1",
                 is_alive=None, on_error=None, connect_timeout=15.0,
                 command_timeout=5.0, poll_interval=0.05):
        self.host, self.port, self.symbols = host, int(port), symbols
        self._is_alive, self._on_error = is_alive or (lambda: True), on_error
        self._connect_timeout, self._command_timeout = float(connect_timeout), float(command_timeout)
        self._poll_interval = float(poll_interval)
        self._cond = threading.Condition()
        self._desired_wifi_on = bool(initial_wifi_on)
        self._applied_wifi_on = self._error = self._sock = None
        self._connected = self._closing = False
        self.hits = 0
        self._thread = threading.Thread(target=self._run, name="gdb-wifi", daemon=True)

    def start(self):
        self._thread.start()

    def _wait_cond(self, ready, timeout, message):
        deadline = time.monotonic() + timeout
        while not ready():
            if self._error:
                raise GdbError(f"GDB WiFi hook failed: {self._error}")
            if self._closing:
                raise GdbError("GDB WiFi hook closed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(message)
            self._cond.wait(timeout=remaining)

    def wait_ready(self, timeout=5.0):
        with self._cond:
            self._wait_cond(lambda: self._connected, timeout, "timed out waiting for GDB WiFi hook")

    def set_wifi_on(self, wifi_on, timeout=5.0):
        want = bool(wifi_on)
        with self._cond:
            if self._closing or self._error:
                raise GdbError(f"GDB WiFi hook failed: {self._error}" if self._error else "GDB WiFi hook is closed")
            if self._connected and self._applied_wifi_on == want and self._desired_wifi_on == want:
                return False
            self._desired_wifi_on = want
            self._cond.notify_all()
            self._wait_cond(lambda: self._applied_wifi_on == want, timeout, "timed out applying WiFi state via GDB")
            return True

    def close(self, timeout=3.0):
        with self._cond:
            self._closing = True
            self._cond.notify_all()
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)
        with suppress(OSError):
            if self._sock is not None:
                self._sock.close()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def _connect(self):
        deadline, last_error = time.monotonic() + self._connect_timeout, None
        while time.monotonic() < deadline:
            with self._cond:
                if self._closing:
                    return None
            if not self._is_alive():
                return None
            try:
                sock = socket.create_connection((self.host, self.port), timeout=1.0)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._sock = sock
                return sock
            except OSError as err:
                last_error = err
                with self._cond:
                    self._cond.wait(timeout=0.05)
        raise ConnectionError(f"could not connect to GDB port {self.port}: {last_error}")

    def _require_ok(self, rsp, cmd):
        reply = rsp.command(cmd)
        if reply != "OK":
            raise GdbProtocolError(f"GDB command {cmd} failed: {reply!r}")

    def _apply_bp(self, rsp, wifi_on):
        op = "z0" if wifi_on else "Z0"
        self._require_ok(rsp, f"{op},{self.symbols.ssid_addr:x},{BREAKPOINT_KIND}")
        with self._cond:
            self._applied_wifi_on, self._connected = wifi_on, True
            self._cond.notify_all()

    def _halt(self, rsp, timeout):
        if rsp.pending_stops:
            return rsp.pending_stops.popleft()
        if b"$" not in rsp._buf:
            rsp.sock.sendall(b"\x03")
        return rsp.wait_stop(timeout=timeout)

    def _detach(self, rsp):
        with suppress(OSError, GdbError, TimeoutError):
            with self._cond:
                armed = self._applied_wifi_on is False
            if armed:
                rsp.command(f"z0,{self.symbols.ssid_addr:x},{BREAKPOINT_KIND}", timeout=1.5)
            rsp.command("D", timeout=1.5)

    def _run(self):
        rsp = None
        try:
            sock = self._connect()
            if sock is None:
                return
            rsp = RspClient(sock, timeout=self._command_timeout)
            rsp.command("?", allow_stop_reply=True)
            rsp.command("qSupported:swbreak+")
            with self._cond:
                want, closing = self._desired_wifi_on, self._closing
            if closing:
                rsp.command("D", timeout=1.5)
                return
            if not want:
                self._apply_bp(rsp, False)
            else:
                with self._cond:
                    self._applied_wifi_on = self._connected = True
                    self._cond.notify_all()
            rsp.send_continue()

            while True:
                with self._cond:
                    closing, want, applied = self._closing, self._desired_wifi_on, self._applied_wifi_on
                if closing:
                    self._halt(rsp, 2.0)
                    self._detach(rsp)
                    return
                if want != applied:
                    self._halt(rsp, self._command_timeout)
                    self._apply_bp(rsp, want)
                    rsp.send_continue()
                    continue
                try:
                    stop = rsp.wait_stop(timeout=self._poll_interval)
                except TimeoutError:
                    continue
                with self._cond:
                    closing, want, applied = self._closing, self._desired_wifi_on, self._applied_wifi_on
                if closing:
                    self._detach(rsp)
                    return
                if not want and ("swbreak" in stop or stop.startswith(("T05", "S05"))):
                    self._require_ok(rsp, f"M{self.symbols.scan_count_addr:x},2:0000")
                    self.hits += 1
                if want != applied:
                    self._apply_bp(rsp, want)
                rsp.send_continue()
        except Exception as err:
            with self._cond:
                closing = self._closing
                if not closing:
                    self._error = str(err)
                self._cond.notify_all()
            if rsp is not None and not closing and not isinstance(err, ConnectionError):
                self._detach(rsp)
            if not closing and self._is_alive() and self._on_error:
                self._on_error(str(err))
        finally:
            sock, self._sock = self._sock, None
            with suppress(OSError):
                if sock is not None:
                    sock.close()
