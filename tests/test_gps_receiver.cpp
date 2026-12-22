// Host unit tests for world/gps_receiver.{h,cpp} using real
// TinyGPSPlus 1.0.3 and the Stage 4 firmware's pure GPS parser headers.
#include "gps_receiver.h"

#include <TinyGPS++.h>
#include "debug_gsv.h"
#include "debug_rf.h"
#include "gps_antenna.h"
#include "gps_utc.h"

#include <cassert>
#include <cctype>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <map>
#include <string>
#include <vector>

static uint32_t g_testMillis = 0;
uint32_t millis() { return g_testMillis; }

namespace {

using namespace emu;

constexpr int64_t kBaseUtcMs = 1776177000000LL; // 2026-04-14T14:30:00Z

std::vector<uint8_t> buildUbx(uint8_t cls, uint8_t id, const std::vector<uint8_t>& p) {
    std::vector<uint8_t> f;
    f.reserve(p.size() + 8);
    f.push_back(0xB5); f.push_back(0x62);
    f.push_back(cls); f.push_back(id);
    f.push_back(static_cast<uint8_t>(p.size() & 0xFF));
    f.push_back(static_cast<uint8_t>(p.size() >> 8));
    f.insert(f.end(), p.begin(), p.end());
    uint8_t a = 0, b = 0;
    for (size_t i = 2; i < f.size(); ++i) {
        a = static_cast<uint8_t>(a + f[i]);
        b = static_cast<uint8_t>(b + a);
    }
    f.push_back(a); f.push_back(b);
    return f;
}

// Exact 52-byte CFG-VALSET sent by 04_trip_logger.ino::sendGpsConfigCommand().
std::vector<uint8_t> sketchValset() {
    return buildUbx(0x06, 0x8A, {
        0x00, 0x01, 0x00, 0x00,
        0xCA, 0x00, 0x91, 0x20, 0, // GLL off
        0xC0, 0x00, 0x91, 0x20, 0, // GSA off
        0xB1, 0x00, 0x91, 0x20, 0, // VTG off
        0xC5, 0x00, 0x91, 0x20, 5, // GSV every 5 epochs
        0xAC, 0x00, 0x91, 0x20, 1, // RMC every epoch
        0xBB, 0x00, 0x91, 0x20, 1, // GGA every epoch
        0x07, 0x00, 0x91, 0x20, 1, // NAV-PVT every epoch
        0x21, 0x00, 0x11, 0x20, 4, // DYNMODEL = automotive
    });
}

struct UbxPacket {
    uint8_t cls = 0, id = 0;
    std::vector<uint8_t> payload;
};

// Strict byte-level stream verifier: every byte must belong to either a
// checksum-valid UBX frame or a checksum-valid NMEA sentence ending in CRLF.
struct StreamVerifier {
    enum class Mode { Idle, Nmea, Ubx } mode = Mode::Idle;
    std::string curNmea;
    std::vector<uint8_t> curUbx;
    uint16_t ubxLen = 0;

    std::vector<std::string> nmeaLines;
    std::vector<UbxPacket> ubxPackets;
    std::map<std::string, int> nmeaCounts;
    int badNmea = 0, badUbx = 0, strayBytes = 0;

    static bool verifyNmea(const std::string& line) {
        if (line.size() < 6 || line[0] != '$') return false;
        const size_t star = line.find('*');
        if (star == std::string::npos || star + 3 != line.size()) return false;
        uint8_t sum = 0;
        for (size_t i = 1; i < star; ++i) sum ^= static_cast<uint8_t>(line[i]);
        char expected[4];
        std::snprintf(expected, sizeof(expected), "%02X", static_cast<unsigned>(sum) & 0xFFU);
        return line[star + 1] == expected[0] && line[star + 2] == expected[1];
    }

    void feed(const uint8_t* data, size_t n) {
        for (size_t i = 0; i < n; ++i) feedByte(data[i]);
    }

    void feedByte(uint8_t c) {
        if (mode == Mode::Idle) {
            if (c == '$') {
                mode = Mode::Nmea;
                curNmea.assign(1, '$');
            } else if (c == 0xB5) {
                mode = Mode::Ubx;
                curUbx.assign(1, 0xB5);
                ubxLen = 0;
            } else {
                ++strayBytes;
            }
            return;
        }
        if (mode == Mode::Nmea) {
            if (c == '\n') {
                if (!curNmea.empty() && curNmea.back() == '\r') curNmea.pop_back();
                if (verifyNmea(curNmea)) {
                    const size_t comma = curNmea.find(',');
                    if (comma != std::string::npos && comma > 1) {
                        nmeaCounts[curNmea.substr(1, comma - 1)]++;
                    }
                    nmeaLines.push_back(curNmea);
                } else {
                    ++badNmea;
                }
                curNmea.clear();
                mode = Mode::Idle;
            } else {
                curNmea.push_back(static_cast<char>(c));
            }
            return;
        }
        // Mode::Ubx
        curUbx.push_back(c);
        if (curUbx.size() == 2 && c != 0x62) { ++badUbx; curUbx.clear(); mode = Mode::Idle; return; }
        if (curUbx.size() == 6) {
            ubxLen = static_cast<uint16_t>(curUbx[4] | (static_cast<uint16_t>(curUbx[5]) << 8));
        }
        if (curUbx.size() >= 6 && curUbx.size() == static_cast<size_t>(ubxLen) + 8) {
            uint8_t a = 0, b = 0;
            for (size_t i = 2; i < curUbx.size() - 2; ++i) {
                a = static_cast<uint8_t>(a + curUbx[i]);
                b = static_cast<uint8_t>(b + a);
            }
            if (a == curUbx[curUbx.size() - 2] && b == curUbx[curUbx.size() - 1]) {
                UbxPacket pkt;
                pkt.cls = curUbx[2];
                pkt.id = curUbx[3];
                pkt.payload.assign(curUbx.begin() + 6, curUbx.end() - 2);
                ubxPackets.push_back(std::move(pkt));
            } else {
                ++badUbx;
            }
            curUbx.clear();
            mode = Mode::Idle;
        }
    }

    bool clean() const {
        return mode == Mode::Idle && badNmea == 0 && badUbx == 0 && strayBytes == 0;
    }
};

uint32_t readLe32(const uint8_t* p) {
    return static_cast<uint32_t>(p[0]) | (static_cast<uint32_t>(p[1]) << 8) |
           (static_cast<uint32_t>(p[2]) << 16) | (static_cast<uint32_t>(p[3]) << 24);
}

uint16_t readLe16(const uint8_t* p) {
    return static_cast<uint16_t>(p[0] | (static_cast<uint16_t>(p[1]) << 8));
}

// Comma-separated fields of "$BODY*CS"; field 0 is the talker and sentence type.
std::vector<std::string> nmeaFields(const std::string& line) {
    const size_t star = line.find('*');
    const std::string body = line.substr(1, (star == std::string::npos ? line.size() : star) - 1);
    std::vector<std::string> out;
    for (size_t start = 0;;) {
        const size_t comma = body.find(',', start);
        out.push_back(body.substr(start, comma == std::string::npos ? std::string::npos : comma - start));
        if (comma == std::string::npos) return out;
        start = comma + 1;
    }
}

// "HHMMSS.00" -> second of the day; -1 when the field is empty or malformed.
int hmsSeconds(const std::string& t) {
    if (t.size() != 9 || t.compare(6, 3, ".00") != 0) return -1;
    for (int i = 0; i < 6; ++i) if (!std::isdigit(static_cast<unsigned char>(t[i]))) return -1;
    const int h = std::stoi(t.substr(0, 2)), m = std::stoi(t.substr(2, 2)), sec = std::stoi(t.substr(4, 2));
    return (h < 24 && m < 60 && sec < 60) ? h * 3600 + m * 60 + sec : -1;
}

int secondOfDay(int64_t utcMs) { return static_cast<int>((utcMs / 1000) % 86400); }

std::string utcDmy(int64_t utcMs) {
    const std::time_t t = static_cast<std::time_t>(utcMs / 1000);
    const std::tm* tm = std::gmtime(&t);
    char buf[16];
    std::snprintf(buf, sizeof(buf), "%02d%02d%02d", tm->tm_mday, tm->tm_mon + 1, tm->tm_year % 100);
    return buf;
}

struct UtcSeen { int rmc = 0, gga = 0, gll = 0, pvt = 0; };

// Checks the UTC fields of every RMC, GGA, GLL and NAV-PVT from line `fromLine` and
// packet `fromUbx` on. With UTC, each time field names a second in [fromUtc - 1 s, toUtc]
// and RMC carries that day's date; without, those fields are empty. NAV-PVT `valid` is
// 0x07 with a fix, 0x03 for UTC without a fix and 0x00 for neither.
UtcSeen checkUtc(const StreamVerifier& sv, size_t fromLine, size_t fromUbx, int64_t fromUtc, int64_t toUtc,
                 bool withUtc, char rmcStatus) {
    UtcSeen seen;
    const int lo = secondOfDay(fromUtc) - 1, hi = secondOfDay(toUtc);
    auto timeOk = [&](const std::string& t) {
        if (!withUtc) return t.empty();
        const int sec = hmsSeconds(t);
        return sec >= lo && sec <= hi;
    };
    for (size_t i = fromLine; i < sv.nmeaLines.size(); ++i) {
        const auto f = nmeaFields(sv.nmeaLines[i]);
        if (f[0] == "GNRMC") {
            assert(f.size() == 14);
            assert(timeOk(f[1]));
            assert(f[2].size() == 1 && f[2][0] == rmcStatus);
            assert(withUtc ? f[9] == utcDmy(toUtc) : f[9].empty());
            ++seen.rmc;
        } else if (f[0] == "GNGGA") {
            assert(f.size() == 15);
            assert(timeOk(f[1]));
            assert(f[6] == (rmcStatus == 'A' ? "1" : "0"));
            ++seen.gga;
        } else if (f[0] == "GNGLL") {
            assert(f.size() == 8);
            assert(timeOk(f[5]));
            assert(f[6] == std::string(1, rmcStatus));
            ++seen.gll;
        }
    }
    for (size_t i = fromUbx; i < sv.ubxPackets.size(); ++i) {
        const auto& pkt = sv.ubxPackets[i];
        if (pkt.cls != 0x01 || pkt.id != 0x07) continue;
        assert(pkt.payload.size() == 92);
        assert(pkt.payload[11] == (rmcStatus == 'A' ? 0x07 : withUtc ? 0x03 : 0x00));
        ++seen.pvt;
    }
    return seen;
}

void drainAt(GpsReceiver& rx, const WorldClock& now, StreamVerifier& sv) {
    uint8_t buf[256];
    for (;;) {
        const size_t n = rx.toFirmware(buf, sizeof(buf), now);
        if (n == 0) break;
        sv.feed(buf, n);
    }
}

void testRouteParsingAndKinematics() {
    std::string err;
    GpsRoute r;

    // Validation failures
    assert(!GpsRoute::parse("park 10\n", r, err));
    assert(!GpsRoute::parse("origin 45.1 -93\n", r, err));       // decimal origin forbidden
    assert(!GpsRoute::parse("origin 45 -93.2\n", r, err));       // decimal origin forbidden
    assert(!GpsRoute::parse("origin 91 -93\n", r, err));         // out of range
    assert(!GpsRoute::parse("origin 45 -93\norigin 45 -93\n", r, err));
    assert(!GpsRoute::parse("origin 45 -93\npark 0\n", r, err));
    assert(!GpsRoute::parse("origin 45 -93\ndrive 90 -5 25\n", r, err));
    assert(!GpsRoute::parse("origin 45 -93\nturn 0 20 15\n", r, err));
    assert(!GpsRoute::parse("origin 45 -93\nbogus 1 2\n", r, err));

    // Valid route with smooth accel/brake and unit suffixes
    const std::string text =
        "# Sample route\n"
        "origin 45 -93 260\n"
        "park 2\n"
        "drive 0 0.5mi 35mph\n"
        "turn 90 25m 15\n"
        "drive 90 0.5km 30\n"
        "park 3\n";
    assert(GpsRoute::parse(text, r, err));
    assert(err.empty());
    const double expectedDist = 0.5 * 1609.344 + (3.14159265358979323846 / 2.0) * 25.0 + 500.0;
    assert(std::fabs(r.distanceM() - expectedDist) < 0.01);
    assert(r.at(0).speedMps == 0.0);
    assert(r.at(r.durationMs()).speedMps == 0.0);
    assert(r.at(r.durationMs() + 60000).speedMps == 0.0);

    // Verify bounded acceleration/braking (no 0->35 mph jumps)
    double prevV = 0.0;
    for (uint64_t ms = 0; ms <= r.durationMs(); ms += 500) {
        const auto s = r.at(ms);
        const double dv = std::fabs(s.speedMps - prevV);
        assert(dv <= 1.35); // <= 2.5 m/s^2 * 0.5 s + rounding margin
        prevV = s.speedMps;
    }
    std::puts("PASS: route parsing and kinematics");
}

void testDefaultsBootAndTimeToFix() {
    GpsReceiver rx;
    GpsSettings s;
    s.timeToFixMs = 3000;
    rx.apply(s, {0, kBaseUtcMs});

    StreamVerifier sv;
    for (uint64_t ms = 10; ms <= 5950; ms += 10) {
        drainAt(rx, {ms, kBaseUtcMs + static_cast<int64_t>(ms)}, sv);
    }
    assert(sv.clean());
    // Boot TXT lines present
    assert(sv.nmeaCounts["GNTXT"] >= 3);
    // All default MAX-M10S NMEA types present, NMEA 4.x talkers, NO NAV-PVT
    assert(sv.nmeaCounts["GNRMC"] == 5);
    assert(sv.nmeaCounts["GNGGA"] == 5);
    assert(sv.nmeaCounts["GNVTG"] == 5);
    assert(sv.nmeaCounts["GNGLL"] == 5);
    assert(sv.nmeaCounts["GNGSA"] == 20); // 4 constellations * 5 epochs
    assert(sv.nmeaCounts["GPGSV"] == 10); // 2 msgs * 5 epochs
    assert(sv.nmeaCounts["GLGSV"] == 5);
    assert(sv.nmeaCounts["GAGSV"] == 5);
    assert(sv.nmeaCounts["GBGSV"] == 5);
    assert(sv.ubxPackets.empty());

    // First 2 epochs (monoMs 1000, 2000 < 3000) have no fix ('V') but already carry UTC, as the
    // backup-kept RTC gives it on a hot start; epochs 3..5 have fix ('A')
    int rmcIdx = 0;
    for (const auto& line : sv.nmeaLines) {
        if (line.rfind("$GNRMC,", 0) != 0) continue;
        const auto f = nmeaFields(line);
        assert(f.size() == 14 && f[2] == (rmcIdx < 2 ? "V" : "A"));
        assert(hmsSeconds(f[1]) == secondOfDay(kBaseUtcMs) + 1 + rmcIdx);
        assert(f[9] == utcDmy(kBaseUtcMs));
        ++rmcIdx;
    }
    assert(rmcIdx == 5);

    // Cold start delay (33 s)
    GpsReceiver cold;
    GpsSettings cs;
    cs.timeToFixMs = 33000;
    cold.apply(cs, {0, kBaseUtcMs});
    StreamVerifier csv;
    for (uint64_t ms = 100; ms <= 35950; ms += 50) {
        drainAt(cold, {ms, kBaseUtcMs + static_cast<int64_t>(ms)}, csv);
    }
    assert(csv.clean());
    int rmcBefore = 0, rmcFix = 0, idx = 0;
    for (const auto& line : csv.nmeaLines) {
        if (line.rfind("$GNRMC,", 0) != 0) continue;
        const size_t c1 = line.find(',', 7);
        const char status = line[c1 + 1];
        if (idx < 32) { assert(status == 'V'); ++rmcBefore; }
        else { assert(status == 'A'); ++rmcFix; }
        ++idx;
    }
    assert(rmcBefore == 32 && rmcFix >= 3);
    std::puts("PASS: default output, boot TXT, and hot/cold time-to-fix");
}

void testValsetAckNakSilentAndRates() {
    const auto valset = sketchValset();
    assert(valset.size() == 52);

    // 1) Silent mode: no reply, defaults unchanged
    {
        GpsReceiver rx;
        GpsSettings s; s.ackMode = GpsAckMode::Silent;
        rx.apply(s, {0, kBaseUtcMs});
        StreamVerifier sv;
        rx.fromFirmware(valset.data(), valset.size(), {500, kBaseUtcMs + 500});
        for (uint64_t ms = 500; ms <= 3950; ms += 25) {
            drainAt(rx, {ms, kBaseUtcMs + static_cast<int64_t>(ms)}, sv);
        }
        assert(sv.clean());
        assert(sv.ubxPackets.empty());
        assert(rx.dynamicModel() == 0);
        assert(sv.nmeaCounts["GNGLL"] == 3 && sv.nmeaCounts["GNVTG"] == 3);
    }

    // 2) NAK mode: ACK-NAK (05 00, payload 06 8A), defaults unchanged
    {
        GpsReceiver rx;
        GpsSettings s; s.ackMode = GpsAckMode::Nak;
        rx.apply(s, {0, kBaseUtcMs});
        StreamVerifier sv;
        rx.fromFirmware(valset.data(), valset.size(), {500, kBaseUtcMs + 500});
        for (uint64_t ms = 500; ms <= 3950; ms += 25) {
            drainAt(rx, {ms, kBaseUtcMs + static_cast<int64_t>(ms)}, sv);
        }
        assert(sv.clean());
        assert(sv.ubxPackets.size() == 1);
        assert(sv.ubxPackets[0].cls == 0x05 && sv.ubxPackets[0].id == 0x00);
        assert(sv.ubxPackets[0].payload == std::vector<uint8_t>({0x06, 0x8A}));
        assert(rx.dynamicModel() == 0);
        assert(sv.nmeaCounts["GNGLL"] == 3);
    }

    // 3) Bad checksum ignored + Ack mode applies configured rates & automotive model
    {
        GpsReceiver rx;
        GpsSettings s; s.ackMode = GpsAckMode::Ack;
        rx.apply(s, {0, kBaseUtcMs});
        StreamVerifier sv;

        auto corrupt = valset;
        corrupt.back() ^= 1;
        rx.fromFirmware(corrupt.data(), corrupt.size(), {200, kBaseUtcMs + 200});
        drainAt(rx, {400, kBaseUtcMs + 400}, sv);
        assert(sv.ubxPackets.empty() && rx.dynamicModel() == 0);

        // Malformed VALSET (truncated key) -> ACK-NAK, no change
        auto malformed = buildUbx(0x06, 0x8A, {0x00, 0x01, 0x00, 0x00, 0xAC, 0x00});
        rx.fromFirmware(malformed.data(), malformed.size(), {420, kBaseUtcMs + 420});
        for (uint64_t ms = 420; ms <= 490; ms += 10) {
            drainAt(rx, {ms, kBaseUtcMs + static_cast<int64_t>(ms)}, sv);
        }
        assert(sv.ubxPackets.size() == 1 && sv.ubxPackets[0].cls == 0x05 && sv.ubxPackets[0].id == 0x00);
        assert(rx.dynamicModel() == 0);

        // Valid VALSET preceded by noise + repeated 0xB5 sync byte, fed 1 byte at a time
        const uint8_t noise[] = {0x00, 0xFF, 0xB5, 0xB5};
        rx.fromFirmware(noise, sizeof(noise), {495, kBaseUtcMs + 495});
        for (size_t i = 0; i < valset.size(); ++i) {
            rx.fromFirmware(&valset[i], 1, {500, kBaseUtcMs + 500});
        }
        for (uint64_t ms = 500; ms <= 900; ms += 10) {
            drainAt(rx, {ms, kBaseUtcMs + static_cast<int64_t>(ms)}, sv);
        }
        assert(sv.ubxPackets.size() == 2 && sv.ubxPackets[1].cls == 0x05 && sv.ubxPackets[1].id == 0x01);
        assert(sv.ubxPackets[1].payload == std::vector<uint8_t>({0x06, 0x8A}));
        assert(rx.dynamicModel() == 4);

        // Observe 15 configured epochs (1000..15000 ms)
        StreamVerifier post;
        for (uint64_t ms = 910; ms <= 15900; ms += 10) {
            drainAt(rx, {ms, kBaseUtcMs + static_cast<int64_t>(ms)}, post);
        }
        assert(post.clean());
        assert(post.nmeaCounts["GNRMC"] == 15);
        assert(post.nmeaCounts["GNGGA"] == 15);
        assert(post.nmeaCounts["GNGLL"] == 0);
        assert(post.nmeaCounts["GNGSA"] == 0);
        assert(post.nmeaCounts["GNVTG"] == 0);
        // GSV every 5th epoch: epochs 0, 5, 10 -> 3 bursts (GP=2 msgs/burst, others 1/burst)
        assert(post.nmeaCounts["GPGSV"] == 6);
        assert(post.nmeaCounts["GLGSV"] == 3);
        assert(post.nmeaCounts["GAGSV"] == 3);
        assert(post.nmeaCounts["GBGSV"] == 3);

        int navPvtCount = 0;
        for (const auto& pkt : post.ubxPackets) {
            assert(pkt.cls == 0x01 && pkt.id == 0x07 && pkt.payload.size() == 92);
            ++navPvtCount;
        }
        assert(navPvtCount == 15);
    }
    std::puts("PASS: CFG-VALSET ACK/NAK/Silent, checksums, and configured rates");
}

void testNavPvtConsistencyAndDeterminism() {
    GpsRoute route;
    std::string err;
    assert(GpsRoute::parse("origin 45 -93 260\ndrive 45 600m 35\n", route, err));

    auto runOnce = [&]() -> std::vector<uint8_t> {
        GpsReceiver rx;
        rx.setRoute(&route, kBaseUtcMs);
        rx.apply(GpsSettings{}, {0, kBaseUtcMs});
        const auto vs = sketchValset();
        rx.fromFirmware(vs.data(), vs.size(), {300, kBaseUtcMs + 300});
        std::vector<uint8_t> stream;
        uint8_t buf[256];
        for (uint64_t ms = 10; ms <= 12500; ms += 10) {
            for (;;) {
                size_t n = rx.toFirmware(buf, sizeof(buf), {ms, kBaseUtcMs + static_cast<int64_t>(ms)});
                if (n == 0) break;
                stream.insert(stream.end(), buf, buf + n);
            }
        }
        return stream;
    };

    const auto s1 = runOnce();
    const auto s2 = runOnce();
    assert(s1 == s2 && !s1.empty()); // deterministic PRNG

    // Cross-check NAV-PVT fields against real TinyGPSPlus RMC/GGA in each epoch
    StreamVerifier sv;
    sv.feed(s1.data(), s1.size());
    assert(sv.clean());

    TinyGPSPlus gps;
    TinyGPSCustom rmcStatus(gps, "GNRMC", 2);
    TinyGPSCustom rmcTime(gps, "GNRMC", 1);
    TinyGPSCustom rmcDate(gps, "GNRMC", 9);
    size_t pvtIdx = 0;
    size_t nmeaIdx = 0;
    int checkedFixEpochs = 0;

    // Collect NAV-PVT packets in order and correlate with each epoch's RMC+GGA
    std::vector<UbxPacket> pvts;
    for (const auto& pkt : sv.ubxPackets) {
        if (pkt.cls == 0x01 && pkt.id == 0x07) pvts.push_back(pkt);
    }
    assert(pvts.size() == 12);

    while (nmeaIdx < sv.nmeaLines.size()) {
        const std::string& line = sv.nmeaLines[nmeaIdx++];
        if (line.rfind("$GNTXT,", 0) == 0) continue;
        for (char c : line) gps.encode(c);
        gps.encode('\r'); gps.encode('\n');
        if (line.rfind("$GNGGA,", 0) != 0) continue;

        assert(pvtIdx < pvts.size());
        const auto& p = pvts[pvtIdx++].payload;
        assert(p.size() == 92);
        const uint8_t fixType = p[20];
        const uint8_t flags = p[21];
        const uint8_t numSv = p[23];
        const uint32_t hAcc = readLe32(p.data() + 40);
        const uint32_t sAcc = readLe32(p.data() + 68);

        if (fixType == 3) {
            assert((flags & 1) == 1);
            assert(p[11] == 0x07);
            assert(numSv == 12 && gps.satellites.value() == 12);
            assert(hAcc >= 2000 && hAcc <= 4000);
            assert(sAcc >= 200 && sAcc <= 400);
            const double pvtLon = static_cast<int32_t>(readLe32(p.data() + 24)) * 1e-7;
            const double pvtLat = static_cast<int32_t>(readLe32(p.data() + 28)) * 1e-7;
            const double pvtAlt = static_cast<int32_t>(readLe32(p.data() + 36)) * 1e-3;
            const double pvtSpd = static_cast<int32_t>(readLe32(p.data() + 60)) * 1e-3;
            const double pvtCog = static_cast<int32_t>(readLe32(p.data() + 64)) * 1e-5;
            assert(std::fabs(pvtLat - gps.location.lat()) < 1e-5);
            assert(std::fabs(pvtLon - gps.location.lng()) < 1e-5);
            assert(std::fabs(pvtAlt - gps.altitude.meters()) < 0.2);
            assert(std::fabs(pvtSpd - gps.speed.mps()) < 0.05);
            assert(std::fabs(pvtCog - gps.course.deg()) < 0.1 || std::fabs(pvtCog - gps.course.deg()) > 359.9);
            assert(readLe16(p.data() + 4) == gps.date.year());
            assert(p[6] == gps.date.month() && p[7] == gps.date.day());
            assert(p[8] == gps.time.hour() && p[9] == gps.time.minute() && p[10] == gps.time.second());
            assert(rmcTime.isValid() && std::strlen(rmcTime.value()) == 9);
            assert(rmcDate.isValid() && std::strlen(rmcDate.value()) == 6);
            struct tm tmv = {};
            tmv.tm_year = gps.date.year() - 1900;
            tmv.tm_mon = gps.date.month() - 1;
            tmv.tm_mday = gps.date.day();
            tmv.tm_hour = gps.time.hour();
            tmv.tm_min = gps.time.minute();
            tmv.tm_sec = gps.time.second();
            assert(gps_utc::validRmcCalendar(tmv));
            ++checkedFixEpochs;
        }
    }
    assert(checkedFixEpochs == 11); // epoch 1 at 1000 ms is < 2000 ms timeToFixMs; epochs 2..12 have fix
    assert(gps.failedChecksum() == 0);
    std::puts("PASS: NAV-PVT consistency with NMEA and deterministic PRNG");
}

void testMonRfSkyVisibleAndAntennaCheck() {
    GpsReceiver rx;
    GpsSettings s;
    s.timeToFixMs = 1000;
    rx.apply(s, {0, kBaseUtcMs});
    const auto vs = sketchValset();
    const auto pollRf = buildUbx(0x0A, 0x38, {});
    rx.fromFirmware(vs.data(), vs.size(), {300, kBaseUtcMs + 300});

    TinyGPSPlus gps;
    TinyGPSCustom rmcStatus(gps, "GNRMC", 2);
    DebugGsv debugGsv;
    GpsAntenna antenna;
    DebugRf lastRf;
    uint8_t lastFixType = 0xFF;
    char lastRmcStatus = 0;

    auto stepTo = [&](uint64_t& ms, uint64_t targetMs, StreamVerifier& sv) {
        while (ms < targetMs) {
            ms += 50;
            if (ms > targetMs) ms = targetMs;
            g_testMillis = static_cast<uint32_t>(ms);
            size_t prevNmea = sv.nmeaLines.size();
            size_t prevUbx = sv.ubxPackets.size();
            drainAt(rx, {ms, kBaseUtcMs + static_cast<int64_t>(ms)}, sv);
            for (size_t i = prevNmea; i < sv.nmeaLines.size(); ++i) {
                for (char c : sv.nmeaLines[i]) {
                    debugGsv.encode(c);
                    if (gps.encode(c)) debugGsv.update(g_testMillis);
                }
                debugGsv.encode('\r'); debugGsv.encode('\n');
                if (gps.encode('\r')) debugGsv.update(g_testMillis);
                if (gps.encode('\n')) debugGsv.update(g_testMillis);
                if (rmcStatus.isUpdated()) lastRmcStatus = rmcStatus.value()[0];
            }
            for (size_t i = prevUbx; i < sv.ubxPackets.size(); ++i) {
                const auto& pkt = sv.ubxPackets[i];
                if (pkt.cls == 0x0A && pkt.id == 0x38) {
                    assert(parseDebugMonRf(pkt.payload.data(), pkt.payload.size(), lastRf));
                } else if (pkt.cls == 0x01 && pkt.id == 0x07 && pkt.payload.size() == 92) {
                    lastFixType = pkt.payload[20];
                }
            }
        }
    };

    StreamVerifier sv;
    uint64_t ms = 300;
    // 1) Open sky + connected antenna: healthy
    stepTo(ms, 5500, sv);
    rx.fromFirmware(pollRf.data(), pollRf.size(), {ms, kBaseUtcMs + static_cast<int64_t>(ms)});
    stepTo(ms, 6000, sv);
    assert(sv.clean());
    assert(lastRmcStatus == 'A' && lastFixType == 3);
    assert(lastRf.valid && lastRf.antenna == 2 && lastRf.power == 1 && lastRf.agcPct <= 50);
    auto sig = debugGsv.signal(g_testMillis);
    assert(sig.heard == 17 && sig.strong >= 12 && sig.maxCno >= 40);
    antenna.update(g_testMillis, lastRf.valid, lastRf.agcPct, sig);
    assert(antenna.observed() && !antenna.active());

    // 2) Garage/tunnel (skyVisible=false, antennaConnected=true): fix lost, sentences continue, antenna healthy
    s.skyVisible = false;
    rx.apply(s, {ms, kBaseUtcMs + static_cast<int64_t>(ms)});
    const size_t nmeaBefore = sv.nmeaLines.size();
    stepTo(ms, ms + 6000, sv);
    assert(sv.nmeaLines.size() > nmeaBefore + 8);
    assert(lastRmcStatus == 'V' && lastFixType == 0);
    // After an earlier fix, losing sky keeps coasted UTC: void RMC with time and date, GGA with time.
    int coastedRmc = 0, coastedGga = 0;
    for (size_t i = nmeaBefore; i < sv.nmeaLines.size(); ++i) {
        const auto f = nmeaFields(sv.nmeaLines[i]);
        if (f[0] == "GNRMC" && f[2] == "V") {
            assert(hmsSeconds(f[1]) >= secondOfDay(kBaseUtcMs) && f[9] == utcDmy(kBaseUtcMs));
            ++coastedRmc;
        } else if (f[0] == "GNGGA" && f[6] == "0") {
            assert(hmsSeconds(f[1]) >= secondOfDay(kBaseUtcMs));
            ++coastedGga;
        }
    }
    assert(coastedRmc >= 4 && coastedGga >= 4);
    lastRf = DebugRf{};
    rx.fromFirmware(pollRf.data(), pollRf.size(), {ms, kBaseUtcMs + static_cast<int64_t>(ms)});
    stepTo(ms, ms + 1000, sv);
    assert(lastRf.valid && lastRf.antenna == 2 && lastRf.agcPct <= 50);
    sig = debugGsv.signal(g_testMillis);
    assert(sig.heard >= 0 && sig.strong == 0);
    antenna.update(g_testMillis, lastRf.valid, lastRf.agcPct, sig);
    assert(antenna.observed() && !antenna.active());

    // 3) Unplugged antenna (antennaConnected=false): firmware's GpsAntenna raises warning after 120 s hold
    s.skyVisible = true;
    s.antennaConnected = false;
    rx.apply(s, {ms, kBaseUtcMs + static_cast<int64_t>(ms)});
    stepTo(ms, ms + 6000, sv);
    assert(lastRmcStatus == 'V' && lastFixType == 0);
    for (int poll = 0; poll < 5; ++poll) { // 5 polls * 30 s = 120 s elapsed from first suspect
        lastRf = DebugRf{};
        rx.fromFirmware(pollRf.data(), pollRf.size(), {ms, kBaseUtcMs + static_cast<int64_t>(ms)});
        stepTo(ms, ms + 1000, sv);
        assert(lastRf.valid && lastRf.antenna == 4 && lastRf.power == 1 && lastRf.agcPct >= 70);
        sig = debugGsv.signal(g_testMillis);
        assert(sig.heard > 0 && sig.strong == 0 && sig.maxCno <= 20);
        antenna.update(g_testMillis, lastRf.valid, lastRf.agcPct, sig);
        if (poll < 4) assert(!antenna.active());
        else assert(antenna.observed() && antenna.active());
        if (poll < 4) stepTo(ms, ms + 29000, sv);
    }

    // 4) Reconnect antenna: fix returns and GpsAntenna clears warning
    s.antennaConnected = true;
    rx.apply(s, {ms, kBaseUtcMs + static_cast<int64_t>(ms)});
    stepTo(ms, ms + 6000, sv);
    lastRf = DebugRf{};
    rx.fromFirmware(pollRf.data(), pollRf.size(), {ms, kBaseUtcMs + static_cast<int64_t>(ms)});
    stepTo(ms, ms + 1000, sv);
    assert(lastRmcStatus == 'A' && lastFixType == 3);
    assert(lastRf.valid && lastRf.antenna == 2 && lastRf.agcPct <= 50);
    antenna.update(g_testMillis, lastRf.valid, lastRf.agcPct, debugGsv.signal(g_testMillis));
    assert(antenna.observed() && !antenna.active());
    assert(sv.clean() && gps.failedChecksum() == 0);
    std::puts("PASS: MON-RF, skyVisible loss, and firmware GpsAntenna detection/recovery");
}

void testPacingPowerOffAndMidDriveReboot() {
    // 1) Strict 960 B/s pacing and exact nextByteMonoMs() wakeup prediction
    {
        GpsReceiver rx;
        rx.apply(GpsSettings{}, {0, kBaseUtcMs});
        std::vector<size_t> perMs(6001, 0);
        StreamVerifier sv;
        uint8_t buf[64];
        for (uint64_t ms = 0; ms <= 6000; ++ms) {
            const uint64_t nextDue = rx.nextByteMonoMs();
            size_t got = 0;
            for (;;) {
                size_t n = rx.toFirmware(buf, sizeof(buf), {ms, kBaseUtcMs + static_cast<int64_t>(ms)});
                if (n == 0) break;
                sv.feed(buf, n);
                got += n;
            }
            perMs[ms] = got;
            if (ms < nextDue) assert(got == 0);
            if (ms == nextDue) assert(got >= 1);
            assert(got <= 1); // at 960 B/s (< 1 B/ms), never > 1 byte per 1 ms step
        }
        assert(sv.clean());
        // Check EVERY 1000 ms window has <= 960 bytes and every 25 ms window <= 24 bytes
        for (size_t t = 0; t + 1000 < perMs.size(); ++t) {
            size_t sum1000 = 0;
            for (size_t k = 1; k <= 1000; ++k) sum1000 += perMs[t + k];
            assert(sum1000 <= 960);
        }
        for (size_t t = 0; t + 25 < perMs.size(); ++t) {
            size_t sum25 = 0;
            for (size_t k = 1; k <= 25; ++k) sum25 += perMs[t + k];
            assert(sum25 <= 24);
        }
    }

    // 1b) Non-aligned UTC start still aligns epochs to UTC whole seconds & nullptr route parks
    {
        GpsReceiver rx;
        rx.setRoute(nullptr, 0);
        const int64_t oddUtc = kBaseUtcMs + 370;
        GpsSettings ns; ns.timeToFixMs = 1000;
        rx.apply(ns, {0, oddUtc});
        StreamVerifier sv;
        for (uint64_t ms = 10; ms <= 3500; ms += 10) {
            drainAt(rx, {ms, oddUtc + static_cast<int64_t>(ms)}, sv);
        }
        assert(sv.clean());
        // Whole UTC seconds in (oddUtc, oddUtc+3500] are +1000, +2000, +3000 -> 3 epochs
        assert(sv.nmeaCounts["GNRMC"] == 3);
        TinyGPSPlus gps;
        for (const auto& line : sv.nmeaLines) {
            for (char c : line) gps.encode(c);
            gps.encode('\r'); gps.encode('\n');
        }
        assert(gps.location.isValid() && gps.speed.mps() < 0.2);
        assert(gps.time.centisecond() == 0);
    }

    // 2) Power-off silence, RAM-only config loss, and mid-drive reboot route continuation
    {
        GpsRoute route;
        std::string err;
        assert(GpsRoute::parse("origin 45 -93 260\ndrive 90 1500m 35\n", route, err));

        GpsReceiver rx;
        rx.setRoute(&route, kBaseUtcMs);
        GpsSettings off; off.powered = false;
        rx.apply(off, {0, kBaseUtcMs});
        assert(rx.nextByteMonoMs() == UINT64_MAX);
        uint8_t buf[64];
        const auto vs = sketchValset();
        rx.fromFirmware(vs.data(), vs.size(), {500, kBaseUtcMs + 500});
        assert(rx.toFirmware(buf, sizeof(buf), {5000, kBaseUtcMs + 5000}) == 0);
        assert(rx.dynamicModel() == 0);

        // Power on, configure, drive for 20 s
        GpsSettings on; on.powered = true; on.timeToFixMs = 2000;
        rx.apply(on, {0, kBaseUtcMs});
        rx.fromFirmware(vs.data(), vs.size(), {300, kBaseUtcMs + 300});
        StreamVerifier sv1;
        for (uint64_t ms = 100; ms <= 20500; ms += 100) {
            drainAt(rx, {ms, kBaseUtcMs + static_cast<int64_t>(ms)}, sv1);
        }
        assert(sv1.clean() && rx.dynamicModel() == 4);

        // Power off at UTC + 21 s, then reboot with monoMs reset to 0 at UTC + 30 s
        rx.apply(off, {21000, kBaseUtcMs + 21000});
        assert(rx.nextByteMonoMs() == UINT64_MAX);
        assert(rx.dynamicModel() == 0);
        assert(rx.toFirmware(buf, sizeof(buf), {25000, kBaseUtcMs + 25000}) == 0);

        const int64_t rebootUtc = kBaseUtcMs + 30000;
        rx.apply(on, {0, rebootUtc});
        StreamVerifier sv2;
        for (uint64_t ms = 100; ms <= 4950; ms += 50) {
            drainAt(rx, {ms, rebootUtc + static_cast<int64_t>(ms)}, sv2);
        }
        assert(sv2.clean());
        // Config lost on power-off -> back to default NMEA (GLL/VTG present, no NAV-PVT)
        assert(sv2.nmeaCounts["GNTXT"] >= 3);
        assert(sv2.nmeaCounts["GNGLL"] == 4 && sv2.nmeaCounts["GNVTG"] == 4);
        assert(sv2.ubxPackets.empty());
        // Position after reboot (~UTC + 34 s) matches route.at(34000), not route.at(4000)
        TinyGPSPlus gps;
        for (const auto& line : sv2.nmeaLines) {
            for (char c : line) gps.encode(c);
            gps.encode('\r'); gps.encode('\n');
        }
        assert(gps.location.isValid());
        const auto expected = route.at(34000);
        const double errM = TinyGPSPlus::distanceBetween(
            gps.location.lat(), gps.location.lng(), expected.latDeg, expected.lonDeg);
        assert(errM < 10.0);
    }
    std::puts("PASS: 960 B/s pacing, power-off silence, RAM config reset, and reboot continuation");
}

void testUtcBeforeFixAndBackupLoss() {
    // NAV-PVT every epoch with RMC, VTG, GGA and GLL; GSV/GSA off so each epoch drains in ~0.35 s
    // and every window below ends with its last epoch fully sent.
    const auto pvtOn = buildUbx(0x06, 0x8A, {
        0x00, 0x01, 0x00, 0x00,
        0xC5, 0x00, 0x91, 0x20, 0, // GSV off
        0xC0, 0x00, 0x91, 0x20, 0, // GSA off
        0x07, 0x00, 0x91, 0x20, 1, // NAV-PVT every epoch
    });
    GpsSettings on; on.timeToFixMs = on.coldFixMs = 3000;
    GpsSettings onNoSky = on; onNoSky.skyVisible = false;
    GpsSettings off; off.powered = false;
    uint64_t mono = 0;
    int64_t utc = kBaseUtcMs;
    auto powerOn = [&](GpsReceiver& rx, const GpsSettings& s, int64_t gapMs) {
        utc = (utc + 999) / 1000 * 1000 + gapMs; // power on at a whole UTC second
        mono = 0;                                // the chip reboots with the receiver
        rx.apply(s, {mono, utc});
        rx.fromFirmware(pvtOn.data(), pvtOn.size(), {mono, utc});
    };
    auto powerCycle = [&](GpsReceiver& rx, const GpsSettings& s) {
        rx.apply(off, {mono, utc});
        powerOn(rx, s, 5000);
    };
    auto drainFor = [&](GpsReceiver& rx, uint64_t ms, StreamVerifier& sv) {
        for (const uint64_t end = mono + ms; mono < end;) { mono += 50; utc += 50; drainAt(rx, {mono, utc}, sv); }
    };
    // Drain `ms` and check that window's sentences; returns what it saw.
    auto window = [&](GpsReceiver& rx, uint64_t ms, StreamVerifier& sv, bool withUtc, char status) {
        const size_t line = sv.nmeaLines.size(), ubx = sv.ubxPackets.size();
        const int64_t from = utc;
        drainFor(rx, ms, sv);
        assert(sv.clean());
        return checkUtc(sv, line, ubx, from, utc, withUtc, status);
    };

    // 1) Backup kept (default): UTC from the first epoch, before the 3 s fix.
    GpsReceiver rx;
    assert(!rx.backupLost());
    powerOn(rx, on, 0);
    StreamVerifier sv;
    UtcSeen seen = window(rx, 2950, sv, true, 'V');
    assert(seen.rmc == 2 && seen.gga == 2 && seen.gll == 2 && seen.pvt == 2);
    assert(rx.utcValid() && !rx.backupLost());

    // 2) After the fix: UTC with an 'A' status.
    drainFor(rx, 1000, sv);
    seen = window(rx, 3000, sv, true, 'A');
    assert(seen.rmc == 3 && seen.gll == 3 && seen.pvt == 3);

    // 3) Sky loss after a fix: void sentences keep coasted UTC, RMC keeps its date.
    rx.apply(onNoSky, {mono, utc});
    drainFor(rx, 2000, sv);
    seen = window(rx, 4000, sv, true, 'V');
    assert(seen.rmc == 4 && seen.gga == 4 && seen.gll == 4 && seen.pvt == 4);

    // 4) An ESP reset (rebaseClock) keeps the receiver and its coasted UTC.
    mono = 0;
    rx.rebaseClock({mono, utc});
    seen = window(rx, 3000, sv, true, 'V');
    assert(seen.rmc >= 2 && seen.gll >= 2 && seen.pvt >= 2);

    // 5) Power cycle with the backup kept, still no sky: UTC straight away, no fix.
    powerCycle(rx, onNoSky);
    StreamVerifier kept;
    seen = window(rx, 3950, kept, true, 'V');
    assert(seen.rmc == 3 && seen.gga == 3 && seen.gll == 3 && seen.pvt == 3);
    assert(rx.utcValid() && !rx.backupLost());

    // 6) Losing the backup while powered changes nothing until the next power-on.
    rx.loseBackup();
    assert(rx.backupLost() && rx.utcValid());
    seen = window(rx, 2000, kept, true, 'V');
    assert(seen.rmc == 2);

    // 7) Power cycle with the backup lost: no time or date anywhere until a fix.
    powerCycle(rx, onNoSky);
    StreamVerifier lost;
    seen = window(rx, 3950, lost, false, 'V');
    assert(seen.rmc == 3 && seen.gga == 3 && seen.gll == 3 && seen.pvt == 3);
    assert(!rx.utcValid() && rx.backupLost());

    // 8) A second power cycle before any fix is still without UTC.
    powerCycle(rx, onNoSky);
    StreamVerifier stillLost;
    seen = window(rx, 4950, stillLost, false, 'V');
    assert(seen.rmc == 4 && seen.gll == 4 && seen.pvt == 4);
    assert(rx.backupLost());

    // 9) Sky returns: the first fix, after 3 s of it, brings UTC and refills the backup.
    rx.apply(on, {mono, utc});
    drainFor(rx, 3000, stillLost);
    seen = window(rx, 3000, stillLost, true, 'A');
    assert(seen.rmc == 3 && seen.pvt == 3);
    assert(rx.utcValid() && !rx.backupLost());

    // 10) So the next power cycle is a hot start with UTC again.
    powerCycle(rx, onNoSky);
    StreamVerifier refilled;
    seen = window(rx, 2950, refilled, true, 'V');
    assert(seen.rmc == 2 && seen.gga == 2 && seen.gll == 2);

    // 11) A receiver whose backup was lost before its first power-on (gps_sim after a power
    //     cut with `gps backup lose`) starts without UTC.
    GpsReceiver cold;
    cold.loseBackup();
    assert(cold.backupLost());
    powerOn(cold, on, 0);
    StreamVerifier coldSv;
    seen = window(cold, 2950, coldSv, false, 'V');
    assert(seen.rmc == 2 && seen.gga == 2 && seen.gll == 2 && seen.pvt == 2);
    drainFor(cold, 1000, coldSv);
    seen = window(cold, 2000, coldSv, true, 'A');
    assert(seen.rmc == 2 && !cold.backupLost());
    std::puts("PASS: UTC before a fix with GPS backup kept or lost, sky loss, reset and power cycles");
}

void testColdStart() {
    GpsSettings on, off, noSky, noAntenna; // default times: 2 s with the backup, 33 s without
    off.powered = noSky.skyVisible = noAntenna.antennaConnected = false;
    uint64_t mono = 0;
    int64_t utc = kBaseUtcMs;
    GpsReceiver rx;
    // Seconds until the first fix, at most `limit`; a fix sets utcValid() after a lost backup.
    auto secondsToFix = [&](int limit) {
        for (int s = 1; s <= limit; ++s) {
            uint8_t bytes[4096];
            mono += 1000; utc += 1000;
            while (rx.toFirmware(bytes, sizeof(bytes), {mono, utc})) {}
            if (rx.utcValid()) return s;
        }
        return 0;
    };
    auto coldPowerOn = [&] { rx.loseBackup(); rx.apply(off, {mono, utc}); rx.apply(on, {mono, utc}); };

    coldPowerOn();
    assert(secondsToFix(60) == 33);

    // Only time with a sky and an antenna counts, and an ESP reset doesn't start it over.
    coldPowerOn();
    assert(secondsToFix(10) == 0);
    rx.apply(noSky, {mono, utc});
    assert(secondsToFix(100) == 0);
    rx.apply(noAntenna, {mono, utc});
    assert(secondsToFix(100) == 0);
    rx.apply(on, {mono, utc});
    mono = 0;
    rx.rebaseClock({mono, utc});
    assert(secondsToFix(60) == 23);

    // A power cut before the fix is another cold start. One after it is a hot start.
    coldPowerOn();
    assert(secondsToFix(20) == 0);
    rx.apply(off, {mono, utc}); rx.apply(on, {mono, utc});
    assert(secondsToFix(60) == 33);
    rx.apply(off, {mono, utc}); rx.apply(on, {mono, utc});
    assert(rx.utcValid() && !rx.backupLost());
    std::puts("PASS: cold start after losing the backup, counted only with a sky to search");
}

void testExampleRouteThroughTinyGps(const std::string& path, double minDurSec, double maxDurSec) {
    GpsRoute route;
    std::string err;
    assert(GpsRoute::load(path, route, err));
    const double durSec = static_cast<double>(route.durationMs()) / 1000.0;
    assert(durSec >= minDurSec && durSec <= maxDurSec);
    assert(route.distanceM() > 500.0);

    // Check smooth acceleration/braking across the committed route
    double prevV = 0.0;
    for (uint64_t ms = 0; ms <= route.durationMs(); ms += 1000) {
        const auto s = route.at(ms);
        assert(std::fabs(s.speedMps - prevV) <= 2.6);
        prevV = s.speedMps;
    }

    GpsReceiver rx;
    // Start route slightly after power-on so hot-start fix is acquired during initial park
    rx.setRoute(&route, kBaseUtcMs);
    GpsSettings settings;
    settings.timeToFixMs = 2000;
    rx.apply(settings, {0, kBaseUtcMs});
    const auto vs = sketchValset();
    rx.fromFirmware(vs.data(), vs.size(), {300, kBaseUtcMs + 300});

    TinyGPSPlus gps;
    TinyGPSCustom rmcStatus(gps, "GNRMC", 2);
    StreamVerifier sv;

    bool havePrev = false;
    double prevLat = 0.0, prevLon = 0.0;
    double prevSpeedMps = 0.0;
    double movingDistM = 0.0;
    double totalDistM = 0.0;
    int fixEpochs = 0;

    const uint64_t totalMs = ((route.durationMs() + 3000) / 1000) * 1000 + 950;
    uint8_t buf[512];
    for (uint64_t ms = 50; ms <= totalMs; ms += 50) {
        g_testMillis = static_cast<uint32_t>(ms);
        size_t prevNmea = sv.nmeaLines.size();
        for (;;) {
            const size_t n = rx.toFirmware(buf, sizeof(buf), {ms, kBaseUtcMs + static_cast<int64_t>(ms)});
            if (n == 0) break;
            sv.feed(buf, n);
        }
        for (size_t i = prevNmea; i < sv.nmeaLines.size(); ++i) {
            const std::string& line = sv.nmeaLines[i];
            for (char c : line) gps.encode(c);
            gps.encode('\r'); gps.encode('\n');
            if (rmcStatus.isUpdated() && rmcStatus.value()[0] == 'A' && gps.location.isValid()) {
                const double lat = gps.location.lat();
                const double lon = gps.location.lng();
                const double spd = gps.speed.isValid() ? gps.speed.mps() : 0.0;
                if (havePrev) {
                    const double step = TinyGPSPlus::distanceBetween(prevLat, prevLon, lat, lon);
                    totalDistM += step;
                    // Moving step rule matching firmware/server (> 2 mph = 0.894 m/s at either end)
                    if (spd > 0.894 || prevSpeedMps > 0.894) movingDistM += step;
                }
                prevLat = lat; prevLon = lon; prevSpeedMps = spd; havePrev = true;
                ++fixEpochs;
            }
        }
    }

    assert(sv.clean());
    assert(gps.failedChecksum() == 0);
    assert(fixEpochs > 100);
    const double movingRelErr = std::fabs(movingDistM - route.distanceM()) / route.distanceM();
    const double totalRelErr = std::fabs(totalDistM - route.distanceM()) / route.distanceM();
    std::printf("PASS: %s (dur=%.0fs, route=%.1fm, tinygps_moving=%.1fm [%.3f%%], total=%.1fm [%.3f%%])\n",
                path.c_str(), durSec, route.distanceM(),
                movingDistM, movingRelErr * 100.0, totalDistM, totalRelErr * 100.0);
    assert(movingRelErr < 0.01);
    assert(totalRelErr < 0.01);
}

void testDegradedSkyModes() {
    GpsRoute route;
    std::string err;
    assert(GpsRoute::parse("origin 45 -93 260\npark 1000\n", route, err));

    struct Stats {
        int epochs = 0, valid = 0, inTripPass = 0, armPass = 0, over2Mph = 0, passOver2Mph = 0;
        uint32_t minHacc = UINT32_MAX, maxHacc = 0, minSacc = UINT32_MAX, maxSacc = 0;
        double maxDriftM = 0.0, maxSpdMps = 0.0, trustedDriftM = 0.0, trustedSpanM = 0.0;
        int rfHeard = -1;
        double maxPositionErrorM = 0.0;
        std::vector<std::pair<double, double>> trustedPositions;
        std::vector<uint8_t> raw;
    };
    auto measure = [&](GpsSkyQuality quality, bool driving = false) -> Stats {
        GpsRoute moving;
        assert(GpsRoute::parse("origin 45 -93 260\ndrive 0 20000m 30\n", moving, err));
        GpsReceiver rx;
        rx.setRoute(driving ? &moving : &route, kBaseUtcMs);
        GpsSettings s;
        s.timeToFixMs = 1000;
        s.skyQuality = quality;
        rx.apply(s, {0, kBaseUtcMs});
        const auto vs = sketchValset();
        const auto pollRf = buildUbx(0x0A, 0x38, {});
        rx.fromFirmware(vs.data(), vs.size(), {300, kBaseUtcMs + 300});

        StreamVerifier sv;
        TinyGPSPlus gps;
        TinyGPSCustom rmcStatus(gps, "GNRMC", 2);
        DebugGsv debugGsv;
        DebugRf lastRf;
        GpsAntenna antenna;
        Stats st;
        uint8_t buf[512];
        const auto origin = route.at(0);

        for (uint64_t ms = 1000; ms <= 901000; ms += 100) {
            if (ms == 30000 || ms == 60000) rx.fromFirmware(pollRf.data(), pollRf.size(), {ms, kBaseUtcMs + int64_t(ms)});
            g_testMillis = uint32_t(ms);
            size_t prevNmea = sv.nmeaLines.size(), prevUbx = sv.ubxPackets.size();
            for (;;) {
                const size_t n = rx.toFirmware(buf, sizeof(buf), {ms, kBaseUtcMs + int64_t(ms)});
                if (n == 0) break;
                if (ms <= 15000) st.raw.insert(st.raw.end(), buf, buf + n);
                sv.feed(buf, n);
            }
            for (size_t i = prevNmea; i < sv.nmeaLines.size(); ++i) {
                for (char c : sv.nmeaLines[i]) {
                    debugGsv.encode(c);
                    if (gps.encode(c)) debugGsv.update(g_testMillis);
                }
                debugGsv.encode('\r'); debugGsv.encode('\n');
                if (gps.encode('\r')) debugGsv.update(g_testMillis);
                if (gps.encode('\n')) debugGsv.update(g_testMillis);
                if (rmcStatus.isUpdated() && rmcStatus.value()[0] == 'A' && gps.location.isValid()) {
                    const double d = TinyGPSPlus::distanceBetween(origin.latDeg, origin.lonDeg,
                                                                  gps.location.lat(), gps.location.lng());
                    if (d > st.maxDriftM) st.maxDriftM = d;
                }
            }
            for (size_t i = prevUbx; i < sv.ubxPackets.size(); ++i) {
                const auto& pkt = sv.ubxPackets[i];
                if (pkt.cls == 0x0A && pkt.id == 0x38) {
                    assert(parseDebugMonRf(pkt.payload.data(), pkt.payload.size(), lastRf));
                    assert(lastRf.valid && lastRf.antenna == 2 && lastRf.agcPct <= 50);
                    antenna.update(g_testMillis, lastRf.valid, lastRf.agcPct, debugGsv.signal(g_testMillis));
                    assert(antenna.observed() && !antenna.active());
                    st.rfHeard = debugGsv.signal(g_testMillis).heard;
                } else if (pkt.cls == 0x01 && pkt.id == 0x07 && pkt.payload.size() == 92) {
                    if (ms < 3000) continue;
                    ++st.epochs;
                    if (pkt.payload[20] == 3 && (pkt.payload[21] & 1)) {
                        ++st.valid;
                        const uint32_t hAcc = readLe32(pkt.payload.data() + 40);
                        const uint32_t sAcc = readLe32(pkt.payload.data() + 68);
                        const double spd = int32_t(readLe32(pkt.payload.data() + 60)) * 1e-3;
                        if (hAcc < st.minHacc) st.minHacc = hAcc;
                        if (hAcc > st.maxHacc) st.maxHacc = hAcc;
                        if (sAcc < st.minSacc) st.minSacc = sAcc;
                        if (sAcc > st.maxSacc) st.maxSacc = sAcc;
                        if (spd > st.maxSpdMps) st.maxSpdMps = spd;
                        const bool inTrip = hAcc <= 10000U && sAcc <= 1000U;
                        const bool arm = hAcc <= 5000U && sAcc <= 500U;
                        if (inTrip) {
                            ++st.inTripPass;
                            const double lat = int32_t(readLe32(pkt.payload.data() + 28)) * 1e-7;
                            const double lon = int32_t(readLe32(pkt.payload.data() + 24)) * 1e-7;
                            // This sample stays within the base UTC day; use the
                            // packet's epoch, independent of UART arrival delay.
                            const auto& p = pkt.payload;
                            const uint64_t elapsed = (p[8] * 3600000ULL + p[9] * 60000ULL + p[10] * 1000ULL)
                                                   - uint64_t(kBaseUtcMs % 86400000);
                            const auto truth = driving ? moving.at(elapsed) : origin;
                            st.maxPositionErrorM = std::max(st.maxPositionErrorM,
                                TinyGPSPlus::distanceBetween(truth.latDeg, truth.lonDeg, lat, lon));
                            st.trustedDriftM = std::max(st.trustedDriftM,
                                TinyGPSPlus::distanceBetween(origin.latDeg, origin.lonDeg, lat, lon));
                            for (const auto& p : st.trustedPositions)
                                st.trustedSpanM = std::max(st.trustedSpanM,
                                    TinyGPSPlus::distanceBetween(p.first, p.second, lat, lon));
                            st.trustedPositions.emplace_back(lat, lon);
                        }
                        if (arm) ++st.armPass;
                        if (spd > 0.894) ++st.over2Mph;
                        if (inTrip && spd > 0.894) ++st.passOver2Mph;
                    }
                }
            }
        }
        assert(sv.clean() && gps.failedChecksum() == 0);
        return st;
    };

    const Stats weak1 = measure(GpsSkyQuality::Weak);
    const Stats weak2 = measure(GpsSkyQuality::Weak);
    assert(weak1.raw == weak2.raw && !weak1.raw.empty()); // deterministic seeded PRNG
    assert(weak1.epochs >= 890 && weak1.valid == weak1.epochs);
    assert(weak1.maxDriftM >= 4.0 && weak1.maxDriftM <= 30.0);
    assert(weak1.maxHacc > weak1.minHacc + 8000U); // hAcc large and varies
    assert(weak1.maxSacc > 1500U && weak1.maxSpdMps > 0.9);
    const double weakPassFrac = double(weak1.inTripPass) / double(weak1.valid);
    assert(weakPassFrac < 0.20); // typical: most fixes fail the in-trip gate

    const Stats urban = measure(GpsSkyQuality::Urban, true);
    const Stats urban2 = measure(GpsSkyQuality::Urban, true);
    assert(urban.raw == urban2.raw && !urban.raw.empty());
    assert(urban.epochs >= 890 && urban.valid == urban.epochs);
    assert(urban.inTripPass == urban.valid && urban.armPass == 0);
    assert(urban.minHacc >= 6000 && urban.maxHacc <= 9000);
    assert(urban.minSacc >= 600 && urban.maxSacc <= 900);
    assert(urban.rfHeard >= 8); // GSV reports C/N0, so the firmware's satellite count isn't zero
    assert(urban.passOver2Mph >= 890 && urban.maxPositionErrorM > 0.2 && urban.maxPositionErrorM < 6.0);
    std::printf("PASS: urban driving 15 min: in-trip=100%% start=0%% (%d fixes)\n", urban.valid);
    const Stats worst = measure(GpsSkyQuality::Worst);
    std::printf("Trusted parked drift/span over 15 min: weak %.2f/%.2f m, worst %.2f/%.2f m\n",
                weak1.trustedDriftM, weak1.trustedSpanM, worst.trustedDriftM, worst.trustedSpanM);
    assert(worst.epochs >= 890 && worst.valid == worst.epochs);
    assert(worst.maxDriftM >= 5.0 && worst.maxDriftM <= 35.0);
    const double worstPassFrac = double(worst.inTripPass) / double(worst.valid);
    assert(worstPassFrac > weakPassFrac && worstPassFrac >= 0.15 && worstPassFrac <= 0.65);
    assert(worst.passOver2Mph > 0); // worst plausible: some passing fixes exceed 2 mph
    std::printf("PASS: degraded sky modes (weak: pass=%.1f%% arm=%.1f%% pass>2mph=%d/%d maxDrift=%.1fm; "
                "worst: pass=%.1f%% arm=%.1f%% pass>2mph=%d/%d maxDrift=%.1fm)\n",
                weakPassFrac * 100.0, 100.0 * weak1.armPass / weak1.valid, weak1.passOver2Mph, weak1.valid, weak1.maxDriftM,
                worstPassFrac * 100.0, 100.0 * worst.armPass / worst.valid, worst.passOver2Mph, worst.valid, worst.maxDriftM);
}

// The route's own `sky` lines, and noise that depends only on the route second and the seed.
void testRouteSkyAndRepeatableNoise() {
    std::string err;
    GpsRoute route;
    assert(GpsRoute::parse("origin 45 -93 260\npark 10\nsky worst # stop\npark 20\nSKY off\ndrive 0 100m 20\nsky urban\n", route, err));
    GpsRoute plain;
    assert(GpsRoute::parse("origin 45 -93 260\npark 30\ndrive 0 100m 20\n", plain, err));
    // Sky lines take no time and no distance, also in the middle of a leg.
    assert(route.durationMs() == plain.durationMs() && route.distanceM() == plain.distanceM());
    assert(route.skyAt(0).visible && route.skyAt(9999).quality == GpsSkyQuality::Clear);
    assert(route.skyAt(10000).quality == GpsSkyQuality::Worst && route.skyAt(29999).quality == GpsSkyQuality::Worst);
    assert(!route.skyAt(30000).visible && !route.skyAt(route.durationMs() - 1).visible);
    assert(route.skyAt(route.durationMs()).quality == GpsSkyQuality::Urban); // stays after the end
    assert(route.skyAt(route.durationMs() + 3600000).quality == GpsSkyQuality::Urban);
    for (const char* bad : {"sky\n", "sky clear\n", "sky weak 10\n", "sky route\n"})
        assert(!GpsRoute::parse(std::string("origin 45 -93\npark 1\n") + bad, plain, err) && err.find("line 3") == 0);
    assert(!GpsRoute::parse("sky weak\norigin 45 -93\npark 1\n", plain, err));
    // Cutting a leg in two to place a sky line doesn't change the drive.
    GpsRoute whole, cut;
    assert(GpsRoute::parse("origin 45 -93\ndrive 90 800m 30\n", whole, err));
    assert(GpsRoute::parse("origin 45 -93\ndrive 90 300m 30\nsky weak\ndrive 90 500m 30\n", cut, err));
    assert(whole.durationMs() == cut.durationMs());
    for (uint64_t ms = 0; ms <= whole.durationMs(); ms += 500) {
        assert(std::fabs(whole.at(ms).speedMps - cut.at(ms).speedMps) < 0.01);
        assert(TinyGPSPlus::distanceBetween(whole.at(ms).latDeg, whole.at(ms).lonDeg, cut.at(ms).latDeg, cut.at(ms).lonDeg) < 0.05);
    }

    // Every NAV-PVT payload by UTC second, for a firmware that behaves in a given way.
    struct Firmware { uint64_t configMs; uint8_t gsvRate; uint64_t rfEveryMs; int64_t powerOnMs; uint8_t fixRate = 1; };
    auto fixes = [](const GpsRoute& r, const Firmware& fw, uint64_t seed) {
        GpsReceiver rx;
        rx.setRoute(&r, kBaseUtcMs);
        rx.setNoiseSeed(seed);
        GpsSettings s;
        s.timeToFixMs = 1000;
        s.followRouteSky = true;
        auto valset = sketchValset();
        valset[6 + 4 + 5 * 3 + 4] = fw.gsvRate;
        for (int item : {4, 5, 6}) valset[6 + 4 + 5 * item + 4] = fw.fixRate; // RMC, GGA, NAV-PVT
        valset = buildUbx(0x06, 0x8A, std::vector<uint8_t>(valset.begin() + 6, valset.end() - 2));
        const auto poll = buildUbx(0x0A, 0x38, {});
        rx.apply(s, {0, kBaseUtcMs + fw.powerOnMs});
        StreamVerifier sv;
        uint8_t buf[512];
        for (uint64_t ms = 0; ms <= 600000; ms += 100) {
            const WorldClock now{ms, kBaseUtcMs + fw.powerOnMs + int64_t(ms)};
            if (ms == fw.configMs) rx.fromFirmware(valset.data(), valset.size(), now);
            if (fw.rfEveryMs && ms > fw.configMs && ms % fw.rfEveryMs == 0) rx.fromFirmware(poll.data(), poll.size(), now);
            while (const size_t n = rx.toFirmware(buf, sizeof(buf), now)) sv.feed(buf, n);
        }
        assert(sv.clean());
        std::map<uint32_t, std::vector<uint8_t>> out;
        for (const auto& pkt : sv.ubxPackets)
            if (pkt.cls == 0x01 && pkt.id == 0x07) out[readLe32(pkt.payload.data())] = pkt.payload;
        return out;
    };
    GpsRoute drive;
    assert(GpsRoute::parse("origin 45 -93 260\npark 60\nsky worst\ndrive 0 5km 30\nsky weak\npark 200\n", drive, err));
    const Firmware usual{500, 5, 30000, 0};
    const auto base = fixes(drive, usual, 0);
    assert(base.size() > 590);
    assert(base == fixes(drive, usual, 0));
    // Asking for GSV more often or polling the antenna at other times leaves every fix alone.
    assert(base == fixes(drive, {500, 1, 7000, 0}, 0));
    assert(base == fixes(drive, {500, 5, 0, 0}, 0));
    // Position drift also moves on in the seconds when no message is due.
    assert(fixes(drive, {500, 1, 0, 0, 2}, 0) == fixes(drive, {500, 0, 0, 0, 2}, 0));
    // A later power-on converges on the same noise, because it comes from the route second.
    const auto late = fixes(drive, {500, 5, 30000, 40000}, 0);
    size_t same = 0, compared = 0;
    for (const auto& [tow, payload] : late) {
        const auto it = base.find(tow);
        if (it == base.end()) continue;
        ++compared;
        same += payload == it->second;
    }
    assert(compared > 500 && same > compared * 8 / 10);
    // Another seed is the same drive with different noise.
    const auto other = fixes(drive, usual, 1);
    size_t differ = 0;
    for (const auto& [tow, payload] : other) differ += payload != base.at(tow);
    assert(other.size() == base.size() && differ > other.size() * 9 / 10);
    // The sky changes on the exact second the route says: 12 satellites in clear sky, 7 in `worst`.
    const uint32_t startTow = uint32_t((kBaseUtcMs - 315964800000LL + 18000LL) % 604800000LL);
    assert(base.at(startTow + 59000)[23] == 12 && base.at(startTow + 60000)[23] == 7);
    // A typed sky overrides the route, and handing control back restores the route's.
    GpsReceiver rx;
    rx.setRoute(&drive, kBaseUtcMs);
    GpsSettings s;
    s.followRouteSky = true;
    rx.apply(s, {0, kBaseUtcMs});
    assert(rx.skyAt(kBaseUtcMs + 59999).quality == GpsSkyQuality::Clear);
    assert(rx.skyAt(kBaseUtcMs + 60000).quality == GpsSkyQuality::Worst);
    s.followRouteSky = false; s.skyVisible = false;
    rx.apply(s, {100, kBaseUtcMs + 100});
    assert(!rx.skyAt(kBaseUtcMs + 60000).visible);
    s.followRouteSky = true;
    rx.apply(s, {200, kBaseUtcMs + 200});
    assert(rx.skyAt(kBaseUtcMs + 60000).visible && rx.skyAt(kBaseUtcMs + 60000).quality == GpsSkyQuality::Worst);
    std::printf("PASS: route sky lines on the exact second; noise from route second and seed only "
                "(late power-on: %zu/%zu fixes identical)\n", same, compared);
}

} // namespace

int main(int argc, char** argv) {
    const std::string routeDir = argc > 1 ? argv[1] : "routes";
    testRouteParsingAndKinematics();
    testDefaultsBootAndTimeToFix();
    testValsetAckNakSilentAndRates();
    testNavPvtConsistencyAndDeterminism();
    testMonRfSkyVisibleAndAntennaCheck();
    testPacingPowerOffAndMidDriveReboot();
    testUtcBeforeFixAndBackupLoss();
    testColdStart();
    testDegradedSkyModes();
    testRouteSkyAndRepeatableNoise();
    testExampleRouteThroughTinyGps(routeDir + "/town_drive.route", 900.0, 1050.0);
    testExampleRouteThroughTinyGps(routeDir + "/short_hop.route", 100.0, 160.0);
    std::puts("ALL GPS RECEIVER TESTS PASSED");
    return 0;
}
