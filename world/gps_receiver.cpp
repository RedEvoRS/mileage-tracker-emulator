#include "gps_receiver.h"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <sstream>

namespace emu {
namespace {

constexpr double kPi = 3.14159265358979323846, kDegToRad = kPi / 180.0, kRadToDeg = 180.0 / kPi;
constexpr double kEarthRadiusM = 6371000.0, kMphToMps = 0.44704, kMilesToM = 1609.344;
constexpr double kKnotsPerMps = 1.0 / 0.514444444, kAccelMps2 = 2.0, kBrakeMps2 = 2.5;
constexpr double kDefaultLat = 45.0, kDefaultLon = -93.0, kDefaultAltM = 250.0, kGeoidSepM = -30.0;
constexpr uint64_t kUnitsPerMs = 960ULL, kUnitsPerByte = 1000ULL;
constexpr size_t kMaxTxQueueBytes = 131072;
constexpr int64_t kGpsEpochUnixMs = 315964800000LL, kGpsLeapMs = 18000LL, kWeekMs = 604800000LL;

double normDeg(double d) { double r = std::fmod(d, 360.0); if (r < 0.0) r += 360.0; return r >= 360.0 ? 0.0 : r; }
double wrap180(double d) { return normDeg(d + 180.0) - 180.0; }
int64_t floorDiv(int64_t a, int64_t b) { return a / b - (a % b != 0 && a < 0 ? 1 : 0); }
uint64_t mix64(uint64_t z) { // SplitMix64 finalizer
    z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
    z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
    return z ^ (z >> 31);
}

void moveGreatCircle(double latDeg, double lonDeg, double brngDeg, double distM, double& oLat, double& oLon) {
    if (distM <= 0.0) { oLat = latDeg; oLon = lonDeg; return; }
    const double a = distM / kEarthRadiusM, la1 = latDeg * kDegToRad, lo1 = lonDeg * kDegToRad, b = brngDeg * kDegToRad;
    const double la2 = std::asin(std::clamp(std::sin(la1) * std::cos(a) + std::cos(la1) * std::sin(a) * std::cos(b), -1.0, 1.0));
    oLat = la2 * kRadToDeg;
    oLon = wrap180((lo1 + std::atan2(std::sin(b) * std::sin(a) * std::cos(la1), std::cos(a) - std::sin(la1) * std::sin(la2))) * kRadToDeg);
}

void moveArc(double latDeg, double lonDeg, double startHdg, double deltaDeg, double rM, double frac,
             double& oLat, double& oLon, double& oHdg) {
    const double t0 = startHdg * kDegToRad, hdg = startHdg + deltaDeg * frac, t1 = hdg * kDegToRad;
    const double sgn = deltaDeg >= 0.0 ? 1.0 : -1.0, cosLat = std::max(std::cos(latDeg * kDegToRad), 1e-6);
    oLat = latDeg + (sgn * rM * (std::sin(t1) - std::sin(t0)) / kEarthRadiusM) * kRadToDeg;
    oLon = wrap180(lonDeg + (sgn * rM * (std::cos(t0) - std::cos(t1)) / (kEarthRadiusM * cosLat)) * kRadToDeg);
    oHdg = normDeg(hdg);
}

std::string toLower(std::string s) {
    for (char& c : s) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    return s;
}
bool stripSuffix(std::string& s, const char* suf) {
    const size_t n = std::strlen(suf);
    if (s.size() <= n || s.compare(s.size() - n, n, suf) != 0) return false;
    s.resize(s.size() - n);
    return true;
}
bool parseWholeInt(const std::string& tok, int& out) {
    size_t i = (!tok.empty() && (tok[0] == '+' || tok[0] == '-')) ? 1 : 0;
    if (i >= tok.size()) return false;
    for (; i < tok.size(); ++i) if (!std::isdigit(static_cast<unsigned char>(tok[i]))) return false;
    char* end = nullptr;
    long v = std::strtol(tok.c_str(), &end, 10);
    if (!end || *end != '\0' || v < -1000 || v > 1000) return false;
    out = int(v);
    return true;
}
bool parseDouble(const std::string& tok, double& out) {
    if (tok.empty()) return false;
    char* end = nullptr;
    double v = std::strtod(tok.c_str(), &end);
    if (!end || *end != '\0' || !std::isfinite(v)) return false;
    out = v;
    return true;
}
bool parseDistance(const std::string& raw, double& outM) {
    std::string t = toLower(raw);
    const double scale = stripSuffix(t, "mi") ? kMilesToM : stripSuffix(t, "km") ? 1000.0 : (stripSuffix(t, "m"), 1.0);
    double v = 0.0;
    if (!parseDouble(t, v) || v <= 0.0) return false;
    outM = v * scale;
    return true;
}
bool parseSpeedMph(const std::string& raw, double& outMps) {
    std::string t = toLower(raw);
    stripSuffix(t, "mph");
    double v = 0.0;
    if (!parseDouble(t, v) || v <= 0.0) return false;
    outMps = v * kMphToMps;
    return true;
}

struct UtcCalendar { int year, month, day, hour, min, sec; };
UtcCalendar utcFromMs(int64_t utcMs) {
    const int64_t secs = floorDiv(utcMs, 1000), days = floorDiv(secs, 86400), rem = secs - days * 86400;
    const int64_t z = days + 719468, era = floorDiv(z, 146097);
    const uint64_t doe = uint64_t(z - era * 146097);
    const uint64_t yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    int64_t y = int64_t(yoe) + era * 400;
    const uint64_t doy = doe - (365 * yoe + yoe / 4 - yoe / 100), mp = (5 * doy + 2) / 153;
    const uint64_t d = doy - (153 * mp + 2) / 5 + 1, m = mp + (mp < 10 ? 3 : -9);
    y += (m <= 2);
    return {int(y), int(m), int(d), int(rem / 3600), int((rem % 3600) / 60), int(rem % 60)};
}

std::string makeNmea(const std::string& body) {
    uint8_t sum = 0;
    for (char c : body) sum ^= static_cast<uint8_t>(c);
    char tail[8];
    std::snprintf(tail, sizeof(tail), "*%02X\r\n", unsigned(sum));
    return "$" + body + tail;
}
std::string formatCoord(double degVal, bool isLat) {
    const uint64_t mm = uint64_t(std::llround(std::fabs(degVal) * 6000000.0));
    const unsigned long long deg = mm / 6000000ULL, rem = mm % 6000000ULL;
    const char hemi = isLat ? (degVal < 0.0 ? 'S' : 'N') : (degVal < 0.0 ? 'W' : 'E');
    char buf[32];
    std::snprintf(buf, sizeof(buf), isLat ? "%02llu%02llu.%05llu,%c" : "%03llu%02llu.%05llu,%c",
                  deg, rem / 100000ULL, rem % 100000ULL, hemi);
    return buf;
}
std::string makeUbx(uint8_t cls, uint8_t id, const uint8_t* payload, uint16_t len) {
    std::string out;
    out.reserve(size_t(len) + 8);
    const uint8_t hdr[6] = {0xB5, 0x62, cls, id, uint8_t(len), uint8_t(len >> 8)};
    uint8_t a = 0, b = 0;
    for (int i = 2; i < 6; ++i) { a = uint8_t(a + hdr[i]); b = uint8_t(b + a); }
    for (uint16_t i = 0; i < len; ++i) { a = uint8_t(a + payload[i]); b = uint8_t(b + a); }
    out.append(reinterpret_cast<const char*>(hdr), 6);
    if (len > 0) out.append(reinterpret_cast<const char*>(payload), len);
    out.push_back(static_cast<char>(a));
    out.push_back(static_cast<char>(b));
    return out;
}

void putLe16(uint8_t* p, uint16_t v) { p[0] = uint8_t(v); p[1] = uint8_t(v >> 8); }
void putLe32(uint8_t* p, uint32_t v) { for (int i = 0; i < 4; ++i) p[i] = uint8_t(v >> (8 * i)); }
void putI32(uint8_t* p, double v) { putLe32(p, uint32_t(int32_t(std::llround(v)))); }
long long clampRound(double v, long long lo, long long hi) { return std::clamp(std::llround(v), lo, hi); }
size_t valsetItemSize(uint32_t key) { constexpr size_t kS[8] = {0, 1, 1, 2, 4, 8, 0, 0}; return kS[(key >> 28) & 7U]; }

struct SvEntry { uint16_t svid; uint8_t elev; uint16_t azim; uint8_t baseCno; };
struct Constellation { const char* talker; char sigId; uint8_t sysId, count; SvEntry svs[5]; };

// 17 satellites across GPS, GLONASS, Galileo, BeiDou (first 3 per constellation used in fix = 12).
constexpr Constellation kConstellations[4] = {
    {"GP", '1', 1, 5, {{2, 52, 83, 44}, {5, 38, 308, 40}, {12, 24, 228, 36}, {18, 62, 175, 45}, {25, 11, 344, 26}}},
    {"GL", '1', 2, 4, {{65, 48, 45, 42}, {72, 35, 142, 38}, {79, 22, 250, 34}, {86, 10, 315, 25}, {0, 0, 0, 0}}},
    {"GA", '7', 3, 4, {{1, 58, 120, 43}, {8, 41, 210, 39}, {15, 28, 300, 35}, {24, 14, 18, 27}, {0, 0, 0, 0}}},
    {"GB", '1', 4, 4, {{6, 55, 65, 41}, {14, 33, 165, 37}, {21, 25, 275, 33}, {28, 12, 10, 24}, {0, 0, 0, 0}}},
};

} // namespace

bool GpsRoute::load(const std::string& path, GpsRoute& out, std::string& error) {
    std::ifstream in(path);
    if (!in) { error = "could not open route file: " + path; return false; }
    std::ostringstream ss; ss << in.rdbuf();
    return parse(ss.str(), out, error);
}

bool GpsRoute::parse(const std::string& text, GpsRoute& out, std::string& error) {
    struct RawLeg { Leg::Kind kind; double startHdg, endHdg, deltaHdg, radiusM, distM, targetV, parkSec; };
    bool haveOrigin = false;
    int originLat = 0, originLon = 0;
    double altM = kDefaultAltM, curHdg = 0.0;
    std::vector<RawLeg> raw;
    std::vector<std::pair<size_t, GpsSky>> skies; // takes effect as raw leg [first] starts

    std::istringstream lines(text);
    std::string line;
    for (size_t lineNo = 1; std::getline(lines, line); ++lineNo) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (const size_t h = line.find('#'); h != std::string::npos) line.resize(h);
        std::istringstream ts(line);
        std::vector<std::string> toks;
        for (std::string t; ts >> t;) toks.push_back(std::move(t));
        if (toks.empty()) continue;

        const std::string cmd = toLower(toks[0]);
        auto fail = [&](const std::string& m) { error = "line " + std::to_string(lineNo) + ": " + m; return false; };

        if (cmd == "origin") {
            if (haveOrigin || !raw.empty()) return fail("origin must appear once before legs");
            if (toks.size() != 3 && toks.size() != 4) return fail("expected: origin <lat_int> <lon_int> [alt_m]");
            if (!parseWholeInt(toks[1], originLat) || originLat < -90 || originLat > 90)
                return fail("origin latitude must be a whole integer in [-90, 90]");
            if (!parseWholeInt(toks[2], originLon) || originLon < -180 || originLon > 180)
                return fail("origin longitude must be a whole integer in [-180, 180]");
            if (toks.size() == 4 && (!parseDouble(toks[3], altM) || altM < -500.0 || altM > 10000.0))
                return fail("invalid origin altitude");
            haveOrigin = true;
        } else if (!haveOrigin) {
            return fail("origin must appear before legs");
        } else if (cmd == "park") {
            double sec = 0.0;
            if (toks.size() != 2 || !parseDouble(toks[1], sec) || sec <= 0.0)
                return fail("expected: park <positive_seconds>");
            raw.push_back({Leg::Kind::Park, curHdg, curHdg, 0, 0, 0, 0, sec});
        } else if (cmd == "drive") {
            double hdg = 0.0, distM = 0.0, spd = 0.0;
            if (toks.size() != 4 || !parseDouble(toks[1], hdg) || !parseDistance(toks[2], distM) || !parseSpeedMph(toks[3], spd))
                return fail("expected: drive <heading_deg> <dist[m|km|mi]> <speed_mph>");
            curHdg = normDeg(hdg);
            raw.push_back({Leg::Kind::Drive, curHdg, curHdg, 0, 0, distM, spd, 0});
        } else if (cmd == "turn") {
            double delta = 0.0, radM = 0.0, spd = 0.0;
            std::string radTok = toks.size() > 2 ? toLower(toks[2]) : "";
            stripSuffix(radTok, "m");
            if (toks.size() != 4 || !parseDouble(toks[1], delta) || delta == 0.0 || std::fabs(delta) > 3600.0 ||
                !parseDouble(radTok, radM) || radM <= 0.0 || !parseSpeedMph(toks[3], spd))
                return fail("expected: turn <nonzero_delta_deg> <radius_m> <speed_mph>");
            const double endHdg = normDeg(curHdg + delta);
            raw.push_back({Leg::Kind::Turn, curHdg, endHdg, delta, radM, std::fabs(delta) * kDegToRad * radM, spd, 0});
            curHdg = endHdg;
        } else if (cmd == "sky") {
            GpsSky sky;
            const std::string mode = toks.size() == 2 ? toLower(toks[1]) : "";
            if (mode == "off") sky.visible = false;
            else if (mode == "weak") sky.quality = GpsSkyQuality::Weak;
            else if (mode == "worst") sky.quality = GpsSkyQuality::Worst;
            else if (mode == "urban") sky.quality = GpsSkyQuality::Urban;
            else if (mode != "on") return fail("expected: sky <on|off|weak|worst|urban>");
            skies.emplace_back(raw.size(), sky);
        } else {
            return fail("unknown command: " + toks[0]);
        }
    }
    if (!haveOrigin) { error = "route missing required origin directive"; return false; }

    // Continuous feasible junction speeds across consecutive legs.
    const size_t n = raw.size();
    std::vector<double> vj(n + 1, 0.0);
    for (size_t i = 1; i < n; ++i) {
        if (raw[i - 1].kind == Leg::Kind::Park || raw[i].kind == Leg::Kind::Park) continue;
        const double v = std::min(raw[i - 1].targetV, raw[i].targetV);
        const double jump = std::fabs(wrap180(raw[i].startHdg - raw[i - 1].endHdg));
        vj[i] = jump > 135.0 ? 0.0 : (jump > 45.0 ? std::min(v, 4.5) : v);
    }
    for (size_t i = 0; i < n; ++i)
        if (raw[i].kind != Leg::Kind::Park)
            vj[i + 1] = std::min(vj[i + 1], std::sqrt(vj[i] * vj[i] + 2.0 * kAccelMps2 * raw[i].distM));
    for (size_t i = n; i-- > 0;)
        if (raw[i].kind != Leg::Kind::Park)
            vj[i] = std::min(vj[i], std::sqrt(vj[i + 1] * vj[i + 1] + 2.0 * kBrakeMps2 * raw[i].distM));

    GpsRoute built;
    built.originLat_ = originLat; built.originLon_ = originLon; built.altM_ = altM;
    double lat = originLat, lon = originLon, hdg = 0.0, cumSec = 0.0;
    built.legs_.reserve(n);

    for (size_t i = 0; i < n; ++i) {
        const RawLeg& r = raw[i];
        Leg leg{r.kind, uint64_t(std::llround(cumSec * 1000.0)),
                lat, lon, r.startHdg, r.deltaHdg, r.radiusM, r.distM, 0, 0, 0, 0, 0, 0, 0, 0};
        double durSec = r.parkSec;
        if (r.kind == Leg::Kind::Park) {
            hdg = r.endHdg;
        } else {
            const double v0 = vj[i], v1 = vj[i + 1], vc = r.targetV, d = r.distM;
            const double dAcc = vc > v0 ? (vc * vc - v0 * v0) / (2.0 * kAccelMps2) : 0.0;
            const double dDec = vc > v1 ? (vc * vc - v1 * v1) / (2.0 * kBrakeMps2) : 0.0;
            leg.v0 = v0; leg.v1 = v1;
            if (dAcc + dDec <= d) {
                leg.vp = vc; leg.dAcc = dAcc; leg.dCruise = d - dAcc - dDec;
                leg.tAcc = (vc - v0) / kAccelMps2; leg.tCruise = leg.dCruise / vc; leg.tDec = (vc - v1) / kBrakeMps2;
            } else {
                const double vp2 = (2.0 * kAccelMps2 * kBrakeMps2 * d + kBrakeMps2 * v0 * v0 + kAccelMps2 * v1 * v1) / (kAccelMps2 + kBrakeMps2);
                leg.vp = std::max({std::sqrt(std::max(0.0, vp2)), v0, v1});
                leg.tAcc = (leg.vp - v0) / kAccelMps2; leg.dAcc = (leg.vp * leg.vp - v0 * v0) / (2.0 * kAccelMps2); leg.tDec = (leg.vp - v1) / kBrakeMps2;
            }
            durSec = leg.tAcc + leg.tCruise + leg.tDec;
            built.totalDistanceM_ += d;
            if (r.kind == Leg::Kind::Drive) { moveGreatCircle(lat, lon, r.startHdg, d, lat, lon); hdg = r.endHdg; }
            else moveArc(lat, lon, r.startHdg, r.deltaHdg, r.radiusM, 1.0, lat, lon, hdg);
        }
        cumSec += durSec;
        built.legs_.push_back(leg);
    }
    built.endLat_ = lat; built.endLon_ = lon; built.endHdg_ = hdg;
    built.totalDurationMs_ = uint64_t(std::llround(cumSec * 1000.0));
    for (const auto& [leg, sky] : skies)
        built.skyChanges_.push_back({leg < n ? built.legs_[leg].startMs : built.totalDurationMs_, sky});
    out = std::move(built); error.clear();
    return true;
}

GpsRoute::Sample GpsRoute::at(uint64_t routeMs) const {
    if (legs_.empty()) return {originLat_, originLon_, 0.0, 0.0, altM_};
    if (routeMs >= totalDurationMs_) return {endLat_, endLon_, 0.0, endHdg_, altM_};

    auto it = std::upper_bound(legs_.begin(), legs_.end(), routeMs,
                               [](uint64_t ms, const Leg& l) { return ms < l.startMs; });
    const Leg& leg = (it == legs_.begin()) ? legs_.front() : *(it - 1);
    if (leg.kind == Leg::Kind::Park || leg.distM <= 0.0)
        return {leg.startLat, leg.startLon, 0.0, leg.startHdg, altM_};

    const double t = std::min(double(routeMs - leg.startMs) * 1e-3, leg.tAcc + leg.tCruise + leg.tDec);
    double s = 0.0, v = 0.0;
    if (t <= leg.tAcc) { v = leg.v0 + kAccelMps2 * t; s = leg.v0 * t + 0.5 * kAccelMps2 * t * t; }
    else if (t <= leg.tAcc + leg.tCruise) { v = leg.vp; s = leg.dAcc + leg.vp * (t - leg.tAcc); }
    else {
        const double u = t - leg.tAcc - leg.tCruise;
        v = std::max(0.0, leg.vp - kBrakeMps2 * u);
        s = leg.dAcc + leg.dCruise + leg.vp * u - 0.5 * kBrakeMps2 * u * u;
    }
    s = std::clamp(s, 0.0, leg.distM);

    double lat = leg.startLat, lon = leg.startLon, hdg = leg.startHdg;
    if (leg.kind == Leg::Kind::Drive) moveGreatCircle(leg.startLat, leg.startLon, leg.startHdg, s, lat, lon);
    else moveArc(leg.startLat, leg.startLon, leg.startHdg, leg.deltaHdg, leg.radiusM, s / leg.distM, lat, lon, hdg);
    return {lat, lon, v, hdg, altM_};
}

GpsSky GpsRoute::skyAt(uint64_t routeMs) const {
    GpsSky sky;
    for (const auto& change : skyChanges_) {
        if (change.startMs > routeMs) break;
        sky = change.sky;
    }
    return sky;
}

uint64_t GpsRoute::nextSkyChange(uint64_t routeMs) const {
    for (const auto& change : skyChanges_)
        if (change.startMs > routeMs) return change.startMs;
    return UINT64_MAX;
}

GpsReceiver::GpsReceiver() = default;
void GpsReceiver::setRoute(const GpsRoute* route, int64_t routeStartUtcMs) { route_ = route; routeStartUtcMs_ = routeStartUtcMs; }

void GpsReceiver::initPowerOn(const WorldClock& now) {
    clockSynced_ = true;
    if (backupLossPending_) { backupUtc_ = false; backupLossPending_ = false; }
    coldStart_ = !backupUtc_; searchMs_ = 0; searchedToUtcMs_ = now.utcMs;
    utcValid_ = backupUtc_; // hot start with backup: UTC before the first fix; lost backup: none until a fix
    powerOnMonoMs_ = lastMonoMs_ = now.monoMs; lastUtcMs_ = now.utcMs;
    nextEpochUtcMs_ = (floorDiv(now.utcMs, 1000) + 1) * 1000;
    epochIndex_ = 0; txWireFreeUnits_ = now.monoMs * kUnitsPerMs;
    driftNorthM_ = driftEastM_ = skyNoise_ = weakSpeedMps_ = 0.0;
    enqueueTx(makeNmea("GNTXT,01,01,02,u-blox AG - www.u-blox.com") +
              makeNmea("GNTXT,01,01,02,ROM SPG 5.10 (7b202e)") +
              makeNmea("GNTXT,01,01,02,PROTVER 34.10") +
              makeNmea("GNTXT,01,01,02,GNSS=GPS;GLO;GAL;BDS"), now.monoMs);
}

void GpsReceiver::resetOnPowerOff() {
    config_ = Config{}; clockSynced_ = utcValid_ = false;
    epochIndex_ = txWireFreeUnits_ = 0;
    txQueue_.clear(); txQueuedBytes_ = 0; rx_ = UbxRx{};
    driftNorthM_ = driftEastM_ = skyNoise_ = weakSpeedMps_ = 0.0;
}

void GpsReceiver::apply(const GpsSettings& settings, const WorldClock& now) {
    const bool wasPowered = settings_.powered;
    if (wasPowered && clockSynced_) {
        advanceEpochs(now);
        countSearch(now.utcMs); // up to here with the old settings
    }
    settings_ = settings;
    if (!settings_.powered) resetOnPowerOff();
    else if (!wasPowered || !clockSynced_) initPowerOn(now);
}

GpsSky GpsReceiver::skyAt(int64_t utcMs) const {
    if (!settings_.followRouteSky) return {settings_.skyVisible, settings_.skyQuality};
    return route_ ? route_->skyAt(routeMsAt(utcMs)) : GpsSky{};
}

// Add the time since the last call to searchMs_, leaving out any stretch without reception.
void GpsReceiver::countSearch(int64_t toUtcMs) {
    while (searchedToUtcMs_ < toUtcMs) {
        int64_t until = toUtcMs;
        if (settings_.followRouteSky && route_) {
            const uint64_t change = route_->nextSkyChange(routeMsAt(searchedToUtcMs_));
            if (change != UINT64_MAX) until = std::min(until, routeStartUtcMs_ + int64_t(change));
        }
        if (settings_.antennaConnected && skyAt(searchedToUtcMs_).visible) searchMs_ += uint64_t(until - searchedToUtcMs_);
        searchedToUtcMs_ = until;
    }
}

void GpsReceiver::loseBackup() { backupLossPending_ = true; }

void GpsReceiver::rebaseClock(const WorldClock& now) {
    if (settings_.powered && clockSynced_ && now.utcMs < lastUtcMs_) {
        // The world clock only goes back when it leaves out the start-up before the
        // first reset. The receiver leaves it out too: it powers on now, with its
        // backup as it was before. A loss since then still waits for the next power-on.
        const bool lossPending = backupLossPending_;
        backupUtc_ = !coldStart_;
        backupLossPending_ = false;
        resetOnPowerOff();
        initPowerOn(now);
        backupLossPending_ = lossPending;
        return;
    }
    // Pending UART bytes keep their remaining wire delay; UTC epochs and RAM
    // configuration survive an ESP reset just as the external GPS does.
    const uint64_t oldUnits = lastMonoMs_ * kUnitsPerMs, newUnits = now.monoMs * kUnitsPerMs;
    auto shifted = [&](uint64_t due) { return newUnits + (due > oldUnits ? due - oldUnits : 0); };
    for (auto& burst : txQueue_) burst.nextDueUnits = shifted(burst.nextDueUnits);
    txWireFreeUnits_ = shifted(txWireFreeUnits_);
    powerOnMonoMs_ = lastMonoMs_ = now.monoMs;
    lastUtcMs_ = now.utcMs;
}

void GpsReceiver::fromFirmware(const uint8_t* data, size_t len, const WorldClock& now) {
    if (!settings_.powered) return;
    advanceEpochs(now);
    if (!data || len == 0) return;

    for (size_t i = 0; i < len; ++i) {
        const uint8_t c = data[i];
        if (rx_.pos == 0) { if (c == 0xB5) rx_.pos = 1; }
        else if (rx_.pos == 1) {
            if (c == 0x62) { rx_.pos = 2; rx_.ckA = rx_.ckB = 0; rx_.len = 0; }
            else if (c != 0xB5) rx_.pos = 0;
        } else if (rx_.pos < 6u || rx_.pos < 6u + rx_.len) {
            rx_.ckA = uint8_t(rx_.ckA + c); rx_.ckB = uint8_t(rx_.ckB + rx_.ckA);
            if (rx_.pos == 2) rx_.cls = c;
            else if (rx_.pos == 3) rx_.id = c;
            else if (rx_.pos == 4) rx_.len = c;
            else if (rx_.pos == 5) {
                rx_.len = uint16_t(rx_.len | (uint16_t(c) << 8));
                if (rx_.len > sizeof(rx_.payload)) { rx_.pos = 0; continue; }
            } else rx_.payload[rx_.pos - 6] = c;
            ++rx_.pos;
        } else if (rx_.pos == 6u + rx_.len) { rx_.ckAOk = (c == rx_.ckA); ++rx_.pos; }
        else {
            if (rx_.ckAOk && c == rx_.ckB) {
                if (rx_.cls == 0x06 && rx_.id == 0x8A) handleCfgValset(rx_.payload, rx_.len, now.monoMs);
                else if (rx_.cls == 0x0A && rx_.id == 0x38 && rx_.len == 0) sendMonRf(now.monoMs);
            }
            rx_.pos = 0;
        }
    }
}

void GpsReceiver::handleCfgValset(const uint8_t* p, uint16_t len, uint64_t monoMs) {
    if (settings_.ackMode == GpsAckMode::Silent) return;
    const uint8_t ackBody[2] = {0x06, 0x8A};
    if (settings_.ackMode == GpsAckMode::Nak) { enqueueTx(makeUbx(0x05, 0x00, ackBody, 2), monoMs); return; }

    struct KeyMap { uint32_t key; uint8_t Config::*field; };
    static constexpr KeyMap kKeys[] = {
        {0x209100ACU, &Config::rateRmc}, {0x209100BBU, &Config::rateGga},
        {0x209100C5U, &Config::rateGsv}, {0x209100C0U, &Config::rateGsa},
        {0x209100B1U, &Config::rateVtg}, {0x209100CAU, &Config::rateGll},
        {0x20910007U, &Config::rateNavPvt}, {0x20110021U, &Config::dynModel},
    };
    bool valid = len > 4 && (p[0] == 0 || p[0] == 1) && ((p[1] & 0x07) != 0);
    Config next = config_;
    for (size_t off = 4; valid && off < len;) {
        if (off + 4 > len) { valid = false; break; }
        const uint32_t key = uint32_t(p[off]) | (uint32_t(p[off + 1]) << 8) |
                             (uint32_t(p[off + 2]) << 16) | (uint32_t(p[off + 3]) << 24);
        off += 4;
        const size_t sz = valsetItemSize(key);
        if (sz == 0 || off + sz > len) { valid = false; break; }
        if (p[1] & 0x01) for (const auto& m : kKeys) if (m.key == key) next.*(m.field) = p[off];
        off += sz;
    }
    if (valid) config_ = next;
    enqueueTx(makeUbx(0x05, valid ? 0x01 : 0x00, ackBody, 2), monoMs);
}

void GpsReceiver::sendMonRf(uint64_t monoMs) {
    startNoise(Noise::Rf, lastUtcMs_);
    const GpsSky sky = skyAt(lastUtcMs_);
    uint8_t p[28] = {};
    p[1] = 1; // version=0, nBlocks=1
    uint8_t* b = p + 4;
    b[1] = 1; b[2] = settings_.antennaConnected ? 2 : 4; b[3] = 1; // jam=ok, ant=OK/OPEN, pwr=ON
    const int mode = !settings_.antennaConnected ? 0
                   : !sky.visible ? 1
                   : sky.quality == GpsSkyQuality::Weak ? 2
                   : sky.quality == GpsSkyQuality::Worst ? 3 : 4;
    static constexpr double kAgc[5] = {6480.0, 1180.0, 1500.0, 1850.0, 2400.0};
    static constexpr double kNoise[5] = {52.0, 72.0, 76.0, 82.0, 88.0};
    static constexpr double kCw[5] = {6.0, 8.0, 8.0, 9.0, 10.0};
    putLe16(b + 12, uint16_t(clampRound(kNoise[mode] + 4.0 * randSigned(), 0, 65535)));
    putLe16(b + 14, uint16_t(clampRound(kAgc[mode] + 60.0 * randSigned(), 0, 8191)));
    b[16] = uint8_t(clampRound(kCw[mode] + 2.0 * randSigned(), 0, 255));
    b[18] = b[20] = 128;
    enqueueTx(makeUbx(0x0A, 0x38, p, sizeof(p)), monoMs);
}

void GpsReceiver::enqueueTx(std::string bytes, uint64_t startMonoMs) {
    if (bytes.empty()) return;
    const uint64_t startUnits = std::max(txWireFreeUnits_, startMonoMs * kUnitsPerMs);
    txWireFreeUnits_ = startUnits + uint64_t(bytes.size()) * kUnitsPerByte;
    txQueuedBytes_ += bytes.size();
    txQueue_.push_back({startUnits + kUnitsPerByte, 0, std::move(bytes)});
    while (txQueuedBytes_ > kMaxTxQueueBytes && txQueue_.size() > 1) {
        txQueuedBytes_ -= (txQueue_.front().bytes.size() - txQueue_.front().offset);
        txQueue_.pop_front();
    }
}

void GpsReceiver::advanceEpochs(const WorldClock& now) {
    if (!settings_.powered) return;
    if (!clockSynced_) initPowerOn(now);
    if (now.monoMs < lastMonoMs_) return;

    if (now.utcMs - nextEpochUtcMs_ > 300000LL) {
        const int64_t targetUtc = (floorDiv(now.utcMs - 61000LL, 1000) + 1) * 1000;
        if (targetUtc > nextEpochUtcMs_) {
            epochIndex_ += uint64_t((targetUtc - nextEpochUtcMs_) / 1000LL);
            nextEpochUtcMs_ = targetUtc;
        }
    }
    while (nextEpochUtcMs_ <= now.utcMs) {
        const uint64_t lagMs = uint64_t(now.utcMs - nextEpochUtcMs_);
        emitEpoch(std::max<uint64_t>(lagMs <= now.monoMs ? now.monoMs - lagMs : 0, powerOnMonoMs_), nextEpochUtcMs_);
        nextEpochUtcMs_ += 1000LL;
        ++epochIndex_;
    }
    lastMonoMs_ = now.monoMs;
    lastUtcMs_ = now.utcMs;
}

void GpsReceiver::emitEpoch(uint64_t epochMonoMs, int64_t epochUtcMs) {
    const uint64_t idx = epochIndex_;
    auto due = [idx](uint8_t r) { return r > 0 && (idx % r) == 0; };
    startNoise(Noise::Fix, epochUtcMs);
    const GpsSky sky = skyAt(epochUtcMs);
    if (sky.quality == GpsSkyQuality::Clear) skyNoise_ = weakSpeedMps_ = 0.0;
    const bool searching = settings_.antennaConnected && sky.visible;
    countSearch(epochUtcMs);
    const bool hasFix = searching && searchMs_ >= (coldStart_ ? settings_.coldFixMs : settings_.timeToFixMs);
    if (hasFix) utcValid_ = backupUtc_ = true;

    GpsRoute::Sample s{kDefaultLat, kDefaultLon, 0.0, 0.0, kDefaultAltM};
    if (route_) s = route_->at(routeMsAt(epochUtcMs));

    double lat = s.latDeg, lon = s.lonDeg, alt = s.altM, spd = 0.0, course = s.courseDeg;
    double hdop = 99.99, pdop = 99.99, vdop = 99.99;
    uint32_t hAccMm = 10000000U, sAccMmps = 20000U;
    uint8_t numSv = 0;
    if (hasFix && sky.quality == GpsSkyQuality::Clear) {
        const bool parked = s.speedMps < 0.2;
        const double sigma = parked ? (config_.dynModel == 4 ? 0.005 : 0.015) : 0.08;
        driftNorthM_ = std::clamp(0.96 * driftNorthM_ + sigma * randNorm(), -3.0, 3.0);
        driftEastM_ = std::clamp(0.96 * driftEastM_ + sigma * randNorm(), -3.0, 3.0);
        const double cosLat = std::max(std::cos(s.latDeg * kDegToRad), 1e-6);
        lat = s.latDeg + (driftNorthM_ / kEarthRadiusM) * kRadToDeg;
        lon = wrap180(s.lonDeg + (driftEastM_ / (kEarthRadiusM * cosLat)) * kRadToDeg);
        alt = s.altM + 0.3 * randSigned();
        spd = parked ? std::max(0.0, (config_.dynModel == 4 ? 0.02 : 0.05) * (0.5 + 0.5 * randSigned()))
                     : std::max(0.0, s.speedMps + 0.06 * randNorm());
        course = normDeg(s.courseDeg + (parked ? 0.0 : 0.4 * randSigned()));
        hAccMm = uint32_t(std::llround(2800.0 + 400.0 * randSigned()));
        sAccMmps = uint32_t(std::llround((config_.dynModel == 4 ? 260.0 : 300.0) + 50.0 * randSigned()));
        hdop = 0.92 + 0.12 * randSigned(); pdop = hdop * 1.55; vdop = hdop * 1.25;
        numSv = 12;
    } else if (hasFix && sky.quality == GpsSkyQuality::Urban) {
        // Usable in-trip accuracy, below the stricter trip-start standard.
        driftNorthM_ = std::clamp(0.90 * driftNorthM_ + 0.35 * randNorm(), -4.0, 4.0);
        driftEastM_ = std::clamp(0.90 * driftEastM_ + 0.35 * randNorm(), -4.0, 4.0);
        const double cosLat = std::max(std::cos(s.latDeg * kDegToRad), 1e-6);
        lat += driftNorthM_ / kEarthRadiusM * kRadToDeg;
        lon = wrap180(lon + driftEastM_ / (kEarthRadiusM * cosLat) * kRadToDeg);
        alt += 0.8 * randSigned();
        spd = s.speedMps < 0.2 ? 0.05 * (1.0 + randSigned())
                             : std::max(0.0, s.speedMps + 0.15 * randNorm());
        course = normDeg(course + 1.0 * randSigned());
        hAccMm = uint32_t(std::llround(7500.0 + 1500.0 * randSigned()));
        sAccMmps = uint32_t(std::llround(750.0 + 150.0 * randSigned()));
        hdop = 1.7; pdop = 2.6; vdop = 2.1;
        numSv = 9;
    } else if (hasFix) {
        // Degraded sky under concrete: valid fix, correlated multipath wander, elevated hAcc/sAcc and speed jitter.
        const bool worst = sky.quality == GpsSkyQuality::Worst;
        const bool parked = s.speedMps < 0.2;
        const double prevN = driftNorthM_, prevE = driftEastM_;
        const double phi = worst ? 0.85 : 0.88, posSigma = worst ? 2.0 : 1.6, maxDrift = worst ? 22.0 : 18.0;
        driftNorthM_ = std::clamp(phi * driftNorthM_ + posSigma * randNorm(), -maxDrift, maxDrift);
        driftEastM_ = std::clamp(phi * driftEastM_ + posSigma * randNorm(), -maxDrift, maxDrift);
        const double cosLat = std::max(std::cos(s.latDeg * kDegToRad), 1e-6);
        lat = s.latDeg + (driftNorthM_ / kEarthRadiusM) * kRadToDeg;
        lon = wrap180(s.lonDeg + (driftEastM_ / (kEarthRadiusM * cosLat)) * kRadToDeg);
        alt = s.altM + 2.5 * randSigned();
        skyNoise_ = std::clamp(0.82 * skyNoise_ + 0.57 * randNorm(), -2.5, 2.5);
        const double hAccM = worst
            ? std::clamp(11.5 + 3.8 * skyNoise_ + 1.2 * randNorm(), 4.5, 32.0)
            : std::clamp(18.0 + 5.5 * skyNoise_ + 2.0 * randNorm(), 7.0, 45.0);
        const double sAccMps = worst
            ? std::clamp(1.15 + 0.35 * skyNoise_ + 0.12 * randNorm(), 0.42, 3.0)
            : std::clamp(1.65 + 0.45 * skyNoise_ + 0.18 * randNorm(), 0.55, 4.0);
        if (parked) {
            weakSpeedMps_ = worst
                ? std::clamp(0.70 * weakSpeedMps_ + 0.55 * randNorm(), -0.85, 3.0)
                : std::clamp(0.65 * weakSpeedMps_ + 0.35 * randNorm(), -0.45, 2.2);
            spd = std::clamp((worst ? 0.85 : 0.45) + weakSpeedMps_, 0.0, worst ? 3.8 : 2.8);
            const double dN = driftNorthM_ - prevN, dE = driftEastM_ - prevE;
            course = (dN * dN + dE * dE > 0.04) ? normDeg(std::atan2(dE, dN) * kRadToDeg) : s.courseDeg;
        } else {
            spd = std::max(0.0, s.speedMps + (worst ? 0.65 : 0.50) * randNorm());
            course = normDeg(s.courseDeg + 4.0 * randSigned());
        }
        hAccMm = uint32_t(std::llround(hAccM * 1000.0));
        sAccMmps = uint32_t(std::llround(sAccMps * 1000.0));
        hdop = std::clamp(hAccM / 4.5, 1.4, 12.0); pdop = hdop * 1.55; vdop = hdop * 1.25;
        numSv = worst ? 7 : 5;
    }

    const UtcCalendar cal = utcFromMs(epochUtcMs);
    char hms[16], dmy[16], buf[256];
    std::snprintf(hms, sizeof(hms), "%02u%02u%02u.00", unsigned(cal.hour) % 100U, unsigned(cal.min) % 100U, unsigned(cal.sec) % 100U);
    std::snprintf(dmy, sizeof(dmy), "%02u%02u%02u", unsigned(cal.day) % 100U, unsigned(cal.month) % 100U, unsigned(((cal.year % 100) + 100) % 100));
    const std::string ll = hasFix ? (formatCoord(lat, true) + "," + formatCoord(lon, false)) : "";
    std::string out; out.reserve(512);

    if (due(config_.rateNavPvt)) {
        uint8_t p[92] = {};
        const int64_t gpsMs = epochUtcMs - kGpsEpochUnixMs + kGpsLeapMs;
        putLe32(p + 0, uint32_t(((gpsMs % kWeekMs) + kWeekMs) % kWeekMs));
        putLe16(p + 4, uint16_t(cal.year));
        p[6] = uint8_t(cal.month); p[7] = uint8_t(cal.day);
        p[8] = uint8_t(cal.hour); p[9] = uint8_t(cal.min); p[10] = uint8_t(cal.sec);
        p[11] = hasFix ? 0x07 : (utcValid_ ? 0x03 : 0x00);
        putLe32(p + 12, hasFix ? 25U : 999999999U);
        p[20] = hasFix ? 3 : 0; p[21] = hasFix ? 1 : 0; p[22] = hasFix ? 0xEA : 0; p[23] = numSv;
        if (hasFix) {
            const double rad = course * kDegToRad;
            putI32(p + 24, lon * 1e7); putI32(p + 28, lat * 1e7);
            putI32(p + 32, (alt + kGeoidSepM) * 1000.0); putI32(p + 36, alt * 1000.0);
            putI32(p + 48, spd * std::cos(rad) * 1000.0); putI32(p + 52, spd * std::sin(rad) * 1000.0);
            putI32(p + 60, spd * 1000.0); putI32(p + 64, course * 1e5); putI32(p + 84, course * 1e5);
        }
        putLe32(p + 40, hAccMm); putLe32(p + 44, hasFix ? (hAccMm * 3U / 2U) : 10000000U);
        putLe32(p + 68, sAccMmps); putLe32(p + 72, (hasFix && spd >= 0.5) ? 500000U : 18000000U);
        putLe16(p + 76, hasFix ? uint16_t(std::llround(pdop * 100.0)) : 9999U);
        out += makeUbx(0x01, 0x07, p, sizeof(p));
    }
    if (due(config_.rateRmc)) {
        if (hasFix) std::snprintf(buf, sizeof(buf), "GNRMC,%s,A,%s,%.3f,%.2f,%s,,,A,V", hms, ll.c_str(), spd * kKnotsPerMps, course, dmy);
        else if (utcValid_) std::snprintf(buf, sizeof(buf), "GNRMC,%s,V,,,,,,,%s,,,N,V", hms, dmy);
        else std::snprintf(buf, sizeof(buf), "GNRMC,,V,,,,,,,,,,N,V");
        out += makeNmea(buf);
    }
    if (due(config_.rateVtg)) {
        if (hasFix) std::snprintf(buf, sizeof(buf), "GNVTG,%.2f,T,,M,%.3f,N,%.3f,K,A", course, spd * kKnotsPerMps, spd * 3.6);
        else std::snprintf(buf, sizeof(buf), "GNVTG,,,,,,,,,N");
        out += makeNmea(buf);
    }
    if (due(config_.rateGga)) {
        if (hasFix) std::snprintf(buf, sizeof(buf), "GNGGA,%s,%s,1,%02u,%.2f,%.1f,M,%.1f,M,,", hms, ll.c_str(), unsigned(numSv), hdop, alt, kGeoidSepM);
        else if (utcValid_) std::snprintf(buf, sizeof(buf), "GNGGA,%s,,,,,0,00,99.99,,,,,,", hms);
        else std::snprintf(buf, sizeof(buf), "GNGGA,,,,,,0,00,99.99,,,,,,");
        out += makeNmea(buf);
    }
    if (due(config_.rateGsa)) {
        for (const auto& c : kConstellations) {
            if (hasFix) std::snprintf(buf, sizeof(buf), "GNGSA,A,3,%02u,%02u,%02u,,,,,,,,,,%.2f,%.2f,%.2f,%u",
                                      c.svs[0].svid, c.svs[1].svid, c.svs[2].svid, pdop, hdop, vdop, unsigned(c.sysId));
            else std::snprintf(buf, sizeof(buf), "GNGSA,A,1,,,,,,,,,,,,,99.99,99.99,99.99,%u", unsigned(c.sysId));
            out += makeNmea(buf);
        }
    }
    if (due(config_.rateGsv)) {
        startNoise(Noise::Signals, epochUtcMs);
        for (const auto& c : kConstellations) {
            const unsigned msgs = (c.count + 3U) / 4U;
            for (unsigned m = 0; m < msgs; ++m) {
                std::snprintf(buf, sizeof(buf), "%sGSV,%u,%u,%02u", c.talker, msgs, m + 1U, unsigned(c.count));
                std::string body = buf;
                for (unsigned k = m * 4U; k < std::min<unsigned>(c.count, (m + 1U) * 4U); ++k) {
                    const SvEntry& sv = c.svs[k];
                    int cno = -1;
                    if (settings_.antennaConnected && sky.visible) {
                        if (sky.quality == GpsSkyQuality::Clear)
                            cno = int(clampRound(sv.baseCno + 2.0 * randSigned(), 15, 52));
                        else if (sky.quality == GpsSkyQuality::Worst && sv.baseCno >= 33)
                            cno = int(clampRound(sv.baseCno - 12.0 + 2.0 * randSigned(), 16, 34));
                        else if (sky.quality == GpsSkyQuality::Weak && sv.baseCno >= 35)
                            cno = int(clampRound(sv.baseCno - 18.0 + 2.0 * randSigned(), 14, 29));
                        else if (sky.quality == GpsSkyQuality::Urban)
                            cno = int(clampRound(sv.baseCno - 6.0 + 2.0 * randSigned(), 15, 46));
                    } else if (!settings_.antennaConnected && sv.baseCno >= 33) {
                        cno = int(clampRound(14.0 + (int(sv.baseCno) - 33) / 2.0 + randSigned(), 13, 20));
                    } else if (settings_.antennaConnected && sv.baseCno >= 35) {
                        cno = int(clampRound(14.0 + (int(sv.baseCno) - 35) + randSigned(), 13, 25));
                    }
                    if (cno > 0) std::snprintf(buf, sizeof(buf), ",%02u,%02u,%03u,%02u", unsigned(sv.svid) % 1000U, unsigned(sv.elev) % 100U, unsigned(sv.azim) % 1000U, unsigned(cno) % 100U);
                    else std::snprintf(buf, sizeof(buf), ",%02u,%02u,%03u,", unsigned(sv.svid) % 1000U, unsigned(sv.elev) % 100U, unsigned(sv.azim) % 1000U);
                    body += buf;
                }
                body += { ',', c.sigId };
                out += makeNmea(body);
            }
        }
    }
    if (due(config_.rateGll)) {
        if (hasFix) std::snprintf(buf, sizeof(buf), "GNGLL,%s,%s,A,A", ll.c_str(), hms);
        else if (utcValid_) std::snprintf(buf, sizeof(buf), "GNGLL,,,,,%s,V,N", hms);
        else std::snprintf(buf, sizeof(buf), "GNGLL,,,,,,V,N");
        out += makeNmea(buf);
    }
    enqueueTx(std::move(out), epochMonoMs);
}

size_t GpsReceiver::toFirmware(uint8_t* out, size_t max, const WorldClock& now) {
    if (!settings_.powered) return 0;
    advanceEpochs(now);
    if (!out || max == 0) return 0;

    const uint64_t nowUnits = now.monoMs * kUnitsPerMs;
    size_t written = 0;
    while (written < max && !txQueue_.empty()) {
        TxBurst& f = txQueue_.front();
        if (f.nextDueUnits > nowUnits) break;
        const uint64_t dueBytes = (nowUnits - f.nextDueUnits) / kUnitsPerByte + 1ULL;
        const size_t take = std::min(max - written, size_t(std::min<uint64_t>(dueBytes, f.bytes.size() - f.offset)));
        std::memcpy(out + written, f.bytes.data() + f.offset, take);
        written += take; f.offset += take; f.nextDueUnits += uint64_t(take) * kUnitsPerByte; txQueuedBytes_ -= take;
        if (f.offset == f.bytes.size()) txQueue_.pop_front();
    }
    return written;
}

uint64_t GpsReceiver::nextByteMonoMs() const {
    if (!settings_.powered) return UINT64_MAX;
    if (!clockSynced_) return 0;
    uint64_t best = txQueue_.empty() ? UINT64_MAX : (txQueue_.front().nextDueUnits + kUnitsPerMs - 1ULL) / kUnitsPerMs;
    uint64_t skip = UINT64_MAX;
    for (uint8_t r : {config_.rateRmc, config_.rateGga, config_.rateGsv, config_.rateGsa,
                      config_.rateVtg, config_.rateGll, config_.rateNavPvt}) {
        if (r == 0) continue;
        const uint64_t rem = epochIndex_ % r;
        skip = std::min<uint64_t>(skip, rem == 0 ? 0 : (r - rem));
    }
    if (skip != UINT64_MAX) {
        const int64_t fireUtc = nextEpochUtcMs_ + int64_t(skip) * 1000LL;
        const uint64_t epochMono = fireUtc > lastUtcMs_ ? lastMonoMs_ + uint64_t(fireUtc - lastUtcMs_) : lastMonoMs_;
        const uint64_t dueMono = (std::max(txWireFreeUnits_, epochMono * kUnitsPerMs) + kUnitsPerByte + kUnitsPerMs - 1ULL) / kUnitsPerMs;
        best = std::min(best, dueMono);
    }
    return best;
}

void GpsReceiver::startNoise(Noise use, int64_t utcMs) {
    // Mix each part in turn, so neighbouring seconds don't share stretches of one sequence.
    const uint64_t second = uint64_t(floorDiv(utcMs - routeStartUtcMs_, 1000));
    rngState_ = mix64(mix64(mix64(0x4D31305355425801ULL ^ noiseSeed_) ^ uint64_t(use)) ^ second);
}
uint64_t GpsReceiver::nextRand() { return mix64(rngState_ += 0x9E3779B97F4A7C15ULL); }
double GpsReceiver::randSigned() { return (double(nextRand() >> 11) * (1.0 / 9007199254740992.0)) * 2.0 - 1.0; }
double GpsReceiver::randNorm() { return randSigned() + randSigned() + randSigned(); }

} // namespace emu
