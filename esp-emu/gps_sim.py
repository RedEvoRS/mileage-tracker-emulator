#!/usr/bin/env python3
"""Minimal u-blox MAX-M10S GPS simulator for ESP-EMU's --uart1-tcp bridge.

Generates synthetic coordinates at runtime (no baked-in real locations), sends
1 Hz NMEA RMC+GGA (plus GSV every 5 epochs), answers UBX CFG-VALSET (06 8A)
with ACK-ACK (05 01), emits UBX NAV-PVT (01 07) once configured, and answers
UBX MON-RF (0A 38) polls.

Optionally connects to ESP-EMU's --cosim-tcp socket as a clock holder
(--cosim-clock HOST:PORT) to run faster than wall-clock time while keeping
1 Hz GPS epochs locked to emulated time.
"""

import argparse
from datetime import datetime, timedelta, timezone
import select
import socket
import struct
import time


def nmea_sentence(body: str) -> bytes:
    ck = 0
    for ch in body.encode("ascii"):
        ck ^= ch
    return f"${body}*{ck:02X}\r\n".encode("ascii")


def ubx_frame(cls: int, msg_id: int, payload: bytes) -> bytes:
    hdr = struct.pack("<BBBBH", 0xB5, 0x62, cls, msg_id, len(payload))
    cka = 0
    ckb = 0
    for b in hdr[2:] + payload:
        cka = (cka + b) & 0xFF
        ckb = (ckb + cka) & 0xFF
    return hdr + payload + bytes((cka, ckb))


def fmt_nmea_deg(val: float, is_lat: bool) -> tuple[str, str]:
    hemi = ("N" if val >= 0 else "S") if is_lat else ("E" if val >= 0 else "W")
    a = abs(val)
    deg = int(a)
    minutes = (a - deg) * 60.0
    width = 2 if is_lat else 3
    return f"{deg:0{width}d}{minutes:07.4f}", hemi


def build_epoch(
    dt: datetime,
    lat: float,
    lon: float,
    speed_mps: float,
    course_deg: float,
    epoch_idx: int,
    include_nav_pvt: bool,
) -> bytes:
    out = bytearray()
    t_str = dt.strftime("%H%M%S.00")
    d_str = dt.strftime("%d%m%y")
    lat_s, ns = fmt_nmea_deg(lat, True)
    lon_s, ew = fmt_nmea_deg(lon, False)
    knots = speed_mps * 1.94384449

    # Construct sentences dynamically so no literal position strings exist in source.
    rmc_body = ",".join([
        "GNRMC", t_str, "A", lat_s, ns, lon_s, ew,
        f"{knots:.2f}", f"{course_deg:.1f}", d_str, "", "", "A",
    ])
    gga_body = ",".join([
        "GNGGA", t_str, lat_s, ns, lon_s, ew,
        "1", "08", "1.0", "100.0", "M", "0.0", "M", "", "",
    ])
    out.extend(nmea_sentence(rmc_body))
    out.extend(nmea_sentence(gga_body))

    if epoch_idx % 5 == 0:
        gsv_body = "GPGSV,1,1,04,01,60,045,42,02,45,135,40,03,35,225,39,04,50,315,41"
        out.extend(nmea_sentence(gsv_body))

    if include_nav_pvt:
        # UBX-NAV-PVT (class 0x01, id 0x07), 92-byte payload.
        payload = bytearray(92)
        sec_of_week = ((dt.weekday() + 1) % 7) * 86400 + dt.hour * 3600 + dt.minute * 60 + dt.second
        itow = sec_of_week * 1000
        struct.pack_into("<IHBBBBB", payload, 0,
                         itow, dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
        payload[11] = 0x07  # validDate | validTime | fullyResolved
        payload[20] = 3     # 3D fix
        payload[21] = 0x01  # gnssFixOK
        payload[23] = 8     # numSV
        struct.pack_into("<ii", payload, 24, int(round(lon * 1e7)), int(round(lat * 1e7)))
        struct.pack_into("<I", payload, 40, 2500)  # hAcc = 2.5 m (<= 5 m arm limit)
        struct.pack_into("<i", payload, 60, int(round(speed_mps * 1000.0)))  # gSpeed mm/s
        struct.pack_into("<I", payload, 68, 200)   # sAcc = 0.2 m/s (<= 0.5 m/s arm limit)
        out.extend(ubx_frame(0x01, 0x07, bytes(payload)))

    return bytes(out)


def build_mon_rf() -> bytes:
    payload = bytearray(28)
    payload[0] = 0  # version
    payload[1] = 1  # nBlocks
    b = 4
    payload[b + 1] = 1  # jammingState = ok
    payload[b + 2] = 2  # antStatus = OK
    payload[b + 3] = 1  # antPower = ON
    struct.pack_into("<H", payload, b + 12, 80)    # noisePerMS
    struct.pack_into("<H", payload, b + 14, 2457)  # agcCnt (~30%)
    payload[b + 16] = 0                            # cwSuppress
    return ubx_frame(0x0A, 0x38, bytes(payload))


class UbxParser:
    def __init__(self) -> None:
        self.buf = bytearray()

    def feed(self, data: bytes) -> list[tuple[int, int, bytes]]:
        self.buf.extend(data)
        frames = []
        while len(self.buf) >= 8:
            idx = self.buf.find(b"\xB5\x62")
            if idx < 0:
                if self.buf and self.buf[-1] == 0xB5:
                    del self.buf[:-1]
                else:
                    self.buf.clear()
                break
            if idx > 0:
                del self.buf[:idx]
            if len(self.buf) < 6:
                break
            length = struct.unpack_from("<H", self.buf, 4)[0]
            total = 6 + length + 2
            if length > 1024:
                del self.buf[:2]
                continue
            if len(self.buf) < total:
                break
            frame = bytes(self.buf[:total])
            del self.buf[:total]
            cka = 0
            ckb = 0
            for b in frame[2:-2]:
                cka = (cka + b) & 0xFF
                ckb = (ckb + cka) & 0xFF
            if cka == frame[-2] and ckb == frame[-1]:
                frames.append((frame[2], frame[3], frame[6:-2]))
        return frames


# --- Minimal protobuf helpers for ESP-EMU --cosim-tcp clock holder ---

def _varint(n: int) -> bytes:
    out = bytearray()
    while n > 0x7F:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _field(num: int, payload: bytes) -> bytes:
    return _varint(num << 3) + payload


def _ld(num: int, inner: bytes) -> bytes:
    return _varint((num << 3) | 2) + _varint(len(inner)) + inner


def _decode_pb(buf: bytes) -> dict[int, object]:
    out: dict[int, object] = {}
    i = 0
    while i < len(buf):
        tag = 0
        shift = 0
        while True:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            shift += 7
            if not (b & 0x80):
                break
        num, wire = tag >> 3, tag & 7
        if wire == 0:
            v = 0
            shift = 0
            while True:
                b = buf[i]
                i += 1
                v |= (b & 0x7F) << shift
                shift += 7
                if not (b & 0x80):
                    break
            out[num] = v
        elif wire == 1:
            out[num] = buf[i:i + 8]
            i += 8
        elif wire == 2:
            n = 0
            shift = 0
            while True:
                b = buf[i]
                i += 1
                n |= (b & 0x7F) << shift
                shift += 7
                if not (b & 0x80):
                    break
            out[num] = buf[i:i + n]
            i += n
        elif wire == 5:
            out[num] = buf[i:i + 4]
            i += 4
        else:
            raise ValueError(f"Unsupported wire type {wire}")
    return out


class CosimClock:
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        # Register with Claim.time (field 23)
        reg = _field(1, _varint(1)) + _ld(2, b"gps-clock") + _ld(3, _ld(23, b""))
        self.send(_ld(4, reg))

    def send(self, msg: bytes) -> None:
        self.sock.sendall(struct.pack("<I", len(msg)) + msg)

    def grant(self, advance_ns: int) -> None:
        self.send(_ld(40, _field(1, _varint(advance_ns))))

    def recv_frame(self) -> tuple[str | None, bytes | None]:
        head = self._recv_exact(4)
        if not head:
            return None, None
        (n,) = struct.unpack("<I", head)
        body = self._recv_exact(n)
        if not body or len(body) < 2:
            return None, None
        (tl,) = struct.unpack("<H", body[:2])
        return body[2:2 + tl].decode(errors="replace"), body[2 + tl:]

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                return b""
            buf.extend(chunk)
        return bytes(buf)


def parse_schedule(spec: str) -> list[tuple[int, float]]:
    out = []
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        dur_s, speed_s = item.split(":", 1)
        out.append((int(dur_s), float(speed_s)))
    if not out:
        raise ValueError("Empty schedule")
    return out


def connect_with_retry(host: str, port: int, timeout_s: float, blocking: bool) -> socket.socket:
    deadline = time.monotonic() + timeout_s
    last_err = None
    while time.monotonic() < deadline:
        try:
            sock = socket.create_connection((host, port), timeout=2.0)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setblocking(blocking)
            return sock
        except OSError as exc:
            last_err = exc
            time.sleep(0.05)
    raise RuntimeError(f"Could not connect to {host}:{port}: {last_err}")


def handle_uart_rx(sock: socket.socket, parser: UbxParser, state: dict) -> bool:
    """Drain any available bytes from firmware UART1 TX; returns False on EOF."""
    while True:
        r, _, _ = select.select([sock], [], [], 0.0)
        if not r:
            return True
        chunk = sock.recv(4096)
        if not chunk:
            return False
        for cls, msg_id, payload in parser.feed(chunk):
            if cls == 0x06 and msg_id == 0x8A:
                sock.sendall(ubx_frame(0x05, 0x01, bytes((cls, msg_id))))
                state["configured"] = True
                print(
                    f"[gps_sim] Received CFG-VALSET ({len(payload)} B) -> sent ACK-ACK; NAV-PVT enabled.",
                    flush=True,
                )
            elif cls == 0x0A and msg_id == 0x38:
                sock.sendall(build_mon_rf())
                print("[gps_sim] Answered MON-RF poll.", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="MAX-M10S GPS simulator over ESP-EMU --uart1-tcp")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5561)
    ap.add_argument("--cosim-clock", default="",
                    help="Optional HOST:PORT of ESP-EMU --cosim-tcp to accelerate emulated time")
    ap.add_argument("--quantum-ms", type=float, default=20.0,
                    help="Emulated-time grant per step with --cosim-clock (default: 20 ms)")
    ap.add_argument("--connect-timeout", type=float, default=15.0)
    ap.add_argument("--lat", type=float, default=10.0, help="Starting latitude (synthetic)")
    ap.add_argument("--lon", type=float, default=20.0, help="Starting longitude (synthetic)")
    ap.add_argument(
        "--schedule",
        default="5:0,25:15,315:0",
        help="Comma-separated secs:mps phases (default: 5s idle, 25s @ 15 m/s, 315s parked)",
    )
    ap.add_argument("--epoch-period", type=float, default=1.0,
                    help="Wall-clock seconds per 1 Hz GPS epoch when not using --cosim-clock")
    ap.add_argument("--start-utc", default="",
                    help="ISO UTC start time (YYYY-MM-DDTHH:MM:SSZ); default is current UTC")
    args = ap.parse_args()

    schedule = parse_schedule(args.schedule)
    if args.start_utc:
        sim_dt = datetime.strptime(args.start_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    else:
        sim_dt = datetime.now(timezone.utc).replace(microsecond=0)

    uart_sock = connect_with_retry(args.host, args.port, args.connect_timeout, blocking=False)
    print(f"[gps_sim] Connected to UART1 {args.host}:{args.port}, schedule={schedule}", flush=True)

    parser = UbxParser()
    state = {"configured": False}
    lat = args.lat
    lon = args.lon
    course_deg = 0.0
    epoch_idx = 0
    total_epochs = sum(d for d, _ in schedule)
    phase_idx = 0
    phase_elapsed = 0

    def send_next_epoch() -> None:
        nonlocal lat, epoch_idx, phase_idx, phase_elapsed, sim_dt
        dur, speed_mps = schedule[phase_idx]
        if speed_mps > 0:
            lat += speed_mps / 111320.0
        pkt = build_epoch(sim_dt, lat, lon, speed_mps, course_deg, epoch_idx, state["configured"])
        uart_sock.sendall(pkt)
        if phase_elapsed == 0:
            print(
                f"[gps_sim] Phase {phase_idx}: {dur}s at {speed_mps:.1f} m/s "
                f"(t={sim_dt.strftime('%H:%M:%SZ')}, nav_pvt={state['configured']})",
                flush=True,
            )
        epoch_idx += 1
        phase_elapsed += 1
        if phase_elapsed >= dur:
            phase_idx += 1
            phase_elapsed = 0
        sim_dt += timedelta(seconds=1)

    wall_t0 = time.monotonic()
    try:
        if args.cosim_clock:
            c_host, c_port_s = args.cosim_clock.rsplit(":", 1)
            cosim_sock = connect_with_retry(c_host, int(c_port_s), args.connect_timeout, blocking=True)
            clock = CosimClock(cosim_sock)
            quantum_ns = int(args.quantum_ms * 1e6)
            next_epoch_ns = 3_000_000_000  # let boot finish before first GPS epoch
            last_at_ns = 0
            print(f"[gps_sim] Holding cosim clock on {args.cosim_clock} (quantum={args.quantum_ms} ms)", flush=True)
            try:
                while True:
                    _topic, payload = clock.recv_frame()
                    if payload is None:
                        break
                    msg = _decode_pb(payload)
                    if 41 in msg:  # TimeWaiting
                        at_ns = int(msg.get(1, 0))
                        if at_ns < last_at_ns:
                            # Chip reset resets sim_time_ns; re-anchor next epoch.
                            next_epoch_ns = at_ns + 3_000_000_000
                        last_at_ns = at_ns
                        if not handle_uart_rx(uart_sock, parser, state):
                            break
                        if epoch_idx < total_epochs and at_ns >= next_epoch_ns:
                            send_next_epoch()
                            next_epoch_ns = at_ns + 1_000_000_000
                        elif epoch_idx >= total_epochs:
                            # Release clock so firmware finishes any post-trip tasks freely.
                            elapsed = time.monotonic() - wall_t0
                            print(
                                f"[gps_sim] Schedule done at sim={at_ns/1e9:.1f}s in {elapsed:.1f}s wall "
                                f"({(at_ns/1e9)/max(elapsed, 0.001):.2f}x real-time); releasing clock.",
                                flush=True,
                            )
                            clock.grant(1 << 62)
                            break
                        clock.grant(quantum_ns)
            finally:
                cosim_sock.close()
        else:
            next_tick = time.monotonic()
            while epoch_idx < total_epochs:
                now = time.monotonic()
                wait = max(0.0, min(0.05, next_tick - now))
                r, _, _ = select.select([uart_sock], [], [], wait)
                if r and not handle_uart_rx(uart_sock, parser, state):
                    print("[gps_sim] Peer closed UART1 TCP socket.", flush=True)
                    break
                if time.monotonic() >= next_tick:
                    send_next_epoch()
                    next_tick += args.epoch_period
    except BrokenPipeError:
        print("[gps_sim] Broken pipe (emulator exited).", flush=True)
    finally:
        uart_sock.close()
    print(f"[gps_sim] Finished after {epoch_idx} epochs (configured={state['configured']}).", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
