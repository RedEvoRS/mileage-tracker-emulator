"""Unit tests for esp-emu/gdb_wifi.py (ELF32 lookup, RSP client, GdbWifiHook)."""

import importlib.util
from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest

SPEC = importlib.util.spec_from_file_location(
    "gdb_wifi", Path(__file__).resolve().parents[1] / "esp-emu/gdb_wifi.py")
gdb_wifi = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gdb_wifi)


def make_synthetic_elf(symbols, *, ei_class=1, ei_data=1):
    """Build a minimal valid ELF32 binary with .strtab and .symtab sections."""
    strtab, symtab = bytearray(b"\x00"), bytearray(16)
    for name, value, size, shndx in symbols:
        off = len(strtab)
        strtab.extend(name.encode("ascii") + b"\x00")
        symtab.extend(struct.pack("<IIIBBH", off, value, size, 0x12, 0, shndx))
    str_off, sym_off = 52, 52 + len(strtab)
    shoff = sym_off + len(symtab)
    shdrs = (
        struct.pack("<10I", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
        + struct.pack("<10I", 0, 3, 0, 0, str_off, len(strtab), 0, 0, 1, 0)
        + struct.pack("<10I", 0, 2, 0, 0, sym_off, len(symtab), 1, 1, 4, 16)
    )
    e_ident = b"\x7fELF" + bytes((ei_class, ei_data, 1)) + b"\x00" * 9
    ehdr = e_ident + struct.pack("<HHIIIIIHHHHHH", 2, 94, 1, 0, 0, shoff, 0, 52, 0, 0, 40, 3, 0)
    return ehdr + bytes(strtab) + bytes(symtab) + shdrs


def recv_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def tcp_pair():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        client = socket.create_connection(srv.getsockname(), timeout=2)
        peer, _ = srv.accept()
        return client, peer


class ElfLookupTests(unittest.TestCase):
    def test_finds_wifi_symbols_from_synthetic_elf(self):
        data = make_synthetic_elf([
            ("unrelated", 0x42000010, 8, 1),
            (gdb_wifi.SSID_SYMBOL, 0x4201A0B0, 23, 1),
            (gdb_wifi.SCAN_COUNT_SYMBOL, 0x3FCAE934, 2, 2),
            ("undef_sym", 0x42099999, 4, 0),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            elf = Path(tmp) / "fw.elf"
            elf.write_bytes(data)
            self.assertEqual(gdb_wifi.find_wifi_symbols(elf), gdb_wifi.WifiSymbols(0x4201A0B0, 0x3FCAE934))

    def test_missing_wrong_size_or_bad_elf_raises(self):
        cases = [
            ("missing", make_synthetic_elf([(gdb_wifi.SSID_SYMBOL, 0x4201A0B0, 23, 1)]), "missing ELF symbol"),
            ("size", make_synthetic_elf([
                (gdb_wifi.SSID_SYMBOL, 0x4201A0B0, 23, 1),
                (gdb_wifi.SCAN_COUNT_SYMBOL, 0x3FCAE934, 4, 2),
            ]), "expected 2"),
            ("elf64", make_synthetic_elf([], ei_class=2), "32-bit little-endian"),
            ("short", b"\x7fELF", "too small"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for label, payload, pattern in cases:
                elf = Path(tmp) / f"{label}.elf"
                elf.write_bytes(payload)
                with self.assertRaisesRegex(gdb_wifi.SymbolLookupError, pattern):
                    gdb_wifi.find_wifi_symbols(elf)


class RspProtocolTests(unittest.TestCase):
    def test_packet_encoding_and_checksum(self):
        self.assertEqual(gdb_wifi.packet_checksum(b"c"), 0x63)
        self.assertEqual(gdb_wifi.encode_packet("c"), b"$c#63")
        self.assertEqual(gdb_wifi.encode_packet("OK"), b"$OK#9a")
        self.assertEqual(gdb_wifi.encode_packet(""), b"$#00")

    def test_partial_reads_bad_checksum_nak_and_retransmit(self):
        client_sock, peer = tcp_pair()
        try:
            rsp = gdb_wifi.RspClient(client_sock, timeout=2.0)
            seen, expected = bytearray(), gdb_wifi.encode_packet("Z0,4201a0b0,3")

            def stub():
                seen.extend(recv_exact(peer, len(expected)))
                peer.sendall(b"-")
                seen.extend(recv_exact(peer, len(expected)))
                peer.sendall(b"+$OK#00")
                self.assertEqual(recv_exact(peer, 1), b"-")
                for b in gdb_wifi.encode_packet("OK"):
                    peer.sendall(bytes((b,)))
                self.assertEqual(recv_exact(peer, 1), b"+")

            t = threading.Thread(target=stub)
            t.start()
            self.assertEqual(rsp.command("Z0,4201a0b0,3"), "OK")
            t.join(timeout=2)
            self.assertEqual(bytes(seen), expected + expected)
        finally:
            client_sock.close()
            peer.close()

    def test_stop_reply_arriving_while_waiting_for_command_reply(self):
        client_sock, peer = tcp_pair()
        try:
            rsp = gdb_wifi.RspClient(client_sock, timeout=2.0)
            stop1, stop2 = "T05swbreak:;thread:1;", "T02thread:1;"

            def stub():
                recv_exact(peer, len(gdb_wifi.encode_packet("D")))
                peer.sendall(gdb_wifi.encode_packet(stop1) + b"+" + gdb_wifi.encode_packet("OK"))
                self.assertEqual(recv_exact(peer, 2), b"++")
                recv_exact(peer, len(gdb_wifi.encode_packet("z0,4201a0b0,3")))
                peer.sendall(b"+" + gdb_wifi.encode_packet(stop2) + gdb_wifi.encode_packet("OK"))
                self.assertEqual(recv_exact(peer, 2), b"++")

            t = threading.Thread(target=stub)
            t.start()
            self.assertEqual(rsp.command("D"), "OK")
            self.assertEqual(rsp.wait_stop(), stop1)
            self.assertEqual(rsp.command("z0,4201a0b0,3"), "OK")
            self.assertEqual(rsp.wait_stop(), stop2)
            t.join(timeout=2)
        finally:
            client_sock.close()
            peer.close()

    def test_timeout_when_stub_silent(self):
        client_sock, peer = tcp_pair()
        try:
            with self.assertRaises(TimeoutError):
                gdb_wifi.RspClient(client_sock, timeout=0.08).wait_stop()
        finally:
            client_sock.close()
            peer.close()


class FakeGdbStub:
    """Loopback GDB RSP server for testing GdbWifiHook without ESP-EMU."""

    def __init__(self):
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.commands, self.breakpoints, self.memory = [], set(), {}
        self.running, self.detached, self._stop_trigger = (threading.Event() for _ in range(3))
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        conn = None
        try:
            conn, _ = self.srv.accept()
            conn.settimeout(0.02)
            buf, halted = bytearray(), True
            while True:
                if not halted and self._stop_trigger.is_set():
                    self._stop_trigger.clear()
                    halted = True
                    self.running.clear()
                    conn.sendall(gdb_wifi.encode_packet("T05swbreak:;thread:1;"))
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    return
                buf.extend(chunk)
                while buf:
                    if buf[0] == 3:
                        del buf[0]
                        halted = True
                        self.running.clear()
                        conn.sendall(gdb_wifi.encode_packet("T02thread:1;"))
                        continue
                    if buf[0] != ord("$"):
                        del buf[0]
                        continue
                    end = buf.find(b"#", 1)
                    if end < 0 or len(buf) < end + 3:
                        break
                    body = bytes(buf[1:end]).decode("ascii")
                    del buf[: end + 3]
                    conn.sendall(b"+")
                    self.commands.append(body)
                    if body == "?":
                        conn.sendall(gdb_wifi.encode_packet("T05thread:1;"))
                    elif body.startswith("qSupported"):
                        conn.sendall(gdb_wifi.encode_packet("swbreak+"))
                    elif body.startswith(("Z0,", "z0,")):
                        addr = body.split(",")[1]
                        (self.breakpoints.add if body[0] == "Z" else self.breakpoints.discard)(addr)
                        conn.sendall(gdb_wifi.encode_packet("OK"))
                    elif body.startswith("M"):
                        head, hexdata = body[1:].split(":", 1)
                        self.memory[head] = hexdata
                        conn.sendall(gdb_wifi.encode_packet("OK"))
                    elif body == "c":
                        halted = False
                        self.running.set()
                    elif body == "D":
                        conn.sendall(gdb_wifi.encode_packet("OK"))
                        self.detached.set()
                        return
        finally:
            if conn:
                conn.close()
            self.srv.close()

    def close(self):
        self._thread.join(timeout=2)


class GdbWifiHookTests(unittest.TestCase):
    def test_toggle_breakpoint_zeroes_scan_count_and_detaches_cleanly(self):
        syms = gdb_wifi.WifiSymbols(0x4201A0B0, 0x3FCAE934)
        stub = FakeGdbStub()
        hook = gdb_wifi.GdbWifiHook(stub.port, syms, initial_wifi_on=True, poll_interval=0.01)
        try:
            hook.start()
            hook.wait_ready(timeout=2.0)
            self.assertTrue(stub.running.wait(timeout=2.0))
            self.assertTrue(hook.set_wifi_on(False, timeout=2.0))
            self.assertFalse(hook.set_wifi_on(False, timeout=2.0))
            self.assertEqual(stub.breakpoints, {"4201a0b0"})
            stub._stop_trigger.set()
            for _ in range(100):
                if hook.hits == 1 and stub.running.is_set():
                    break
                threading.Event().wait(0.01)
            self.assertEqual((hook.hits, stub.memory.get("3fcae934,2")), (1, "0000"))
            self.assertTrue(stub.running.is_set())
            self.assertTrue(hook.set_wifi_on(True, timeout=2.0))
            self.assertEqual(stub.breakpoints, set())
        finally:
            hook.close(timeout=2.0)
            stub.close()
        self.assertTrue(stub.detached.is_set())

    def test_initial_wifi_off_arms_breakpoint_before_first_continue(self):
        syms = gdb_wifi.WifiSymbols(0x4201A0B0, 0x3FCAE934)
        stub = FakeGdbStub()
        hook = gdb_wifi.GdbWifiHook(stub.port, syms, initial_wifi_on=False, poll_interval=0.01)
        try:
            hook.start()
            hook.wait_ready(timeout=2.0)
            self.assertTrue(stub.running.wait(timeout=2.0))
            self.assertEqual(stub.breakpoints, {"4201a0b0"})
            self.assertLess(stub.commands.index("Z0,4201a0b0,3"), stub.commands.index("c"))
        finally:
            hook.close(timeout=2.0)
            stub.close()
        self.assertEqual(stub.breakpoints, set())
        self.assertTrue(stub.detached.is_set())


if __name__ == "__main__":
    unittest.main()
